"""Atualização pelo GitHub antes de abrir o servidor, usando apenas a biblioteca padrão."""
import ast
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid
from zipfile import ZipFile, ZIP_DEFLATED


MAX_DOWNLOAD = 40 * 1024 * 1024
MAX_EXTRAIDO = 100 * 1024 * 1024
OBRIGATORIOS = {'app.py', 'db.py', 'config.py', 'iniciar.py', 'atualizador.py',
                'requirements.txt', 'templates/vendas.html', 'static/style.css'}
ARQUIVOS_RAIZ = {'requirements.txt', 'Iniciar Sistema.bat', 'README.md', '.gitignore',
                 'atualizacao.json', 'config.exemplo.json'}


class ErroAtualizacao(Exception):
    pass


class FalhaRestauracao(ErroAtualizacao):
    """Impede iniciar uma instalação cuja recuperação ainda não foi concluída."""


@dataclass
class Resultado:
    atualizado: bool = False
    commit: str = ''
    python: Path | None = None


class RedirecionamentoGitHub(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destino = urlparse(newurl)
        if destino.scheme != 'https' or destino.hostname not in ('api.github.com', 'codeload.github.com'):
            raise ErroAtualizacao('O GitHub retornou um endereço de download inesperado.')
        novo = super().redirect_request(req, fp, code, msg, headers, newurl)
        if novo is not None and destino.hostname != urlparse(req.full_url).hostname:
            novo.remove_header('Authorization')
        return novo


class ClienteGitHub:
    def __init__(self, token='', timeout=8):
        self.token = token
        self.timeout = timeout
        self.opener = build_opener(RedirecionamentoGitHub())

    def _abrir(self, caminho, accept='application/vnd.github+json'):
        headers = {'Accept': accept,
                   'User-Agent': 'Emporio-Xerem-Atualizador',
                   'X-GitHub-Api-Version': '2026-03-10'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        try:
            return self.opener.open(Request('https://api.github.com' + caminho, headers=headers),
                                    timeout=self.timeout)
        except HTTPError as erro:
            if erro.code in (401, 403, 404):
                raise ErroAtualizacao('Confira o repositório e a permissão de leitura do token.') from None
            raise ErroAtualizacao('O GitHub está indisponível para atualização.') from None
        except (URLError, TimeoutError, OSError):
            raise ErroAtualizacao('Sem conexão com o GitHub.') from None

    def commit(self, repositorio, branch):
        with self._abrir(f'/repos/{repositorio}/commits/{quote(branch, safe="")}',
                         accept='application/vnd.github.sha') as resposta:
            dados = resposta.read(4096)
        try:
            sha = dados.decode('ascii').strip()
            if not re.fullmatch('[0-9a-fA-F]{40}', sha):
                raise ValueError
            return sha
        except (ValueError, UnicodeError):
            raise ErroAtualizacao('Resposta de versão inválida.') from None

    def baixar(self, repositorio, commit, destino):
        with self._abrir(f'/repos/{repositorio}/zipball/{commit}') as resposta, destino.open('wb') as arquivo:
            tamanho = 0
            while bloco := resposta.read(128 * 1024):
                tamanho += len(bloco)
                if tamanho > MAX_DOWNLOAD:
                    raise ErroAtualizacao('O pacote de atualização ultrapassa o tamanho permitido.')
                arquivo.write(bloco)


def _ler_json(path):
    if not path.exists():
        return {}
    try:
        dados = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(dados, dict):
            raise ValueError
        return dados
    except (OSError, ValueError):
        raise ErroAtualizacao(f'Confira o arquivo {path.name}: JSON inválido.') from None


def carregar_configuracao(root):
    config = _ler_json(root / 'atualizacao.json')
    config.update(_ler_json(root / 'atualizacao.local.json'))
    config['token'] = os.getenv('PIZZARIA_GITHUB_TOKEN') or config.get('token', '')
    repo = config.get('repositorio', '')
    branch = config.get('branch', 'main')
    if not isinstance(repo, str) or (repo and not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)):
        raise ErroAtualizacao('Use o repositório no formato usuario/nome-do-projeto.')
    if not isinstance(branch, str) or not branch.strip() or any(ord(c) < 32 for c in branch):
        raise ErroAtualizacao('A branch de atualização é inválida.')
    if not isinstance(config['token'], str):
        raise ErroAtualizacao('O token de atualização é inválido.')
    return config


def _permitido(relativo):
    path = PurePosixPath(relativo)
    if not path.parts or path.is_absolute() or any(p in ('', '.', '..') for p in path.parts):
        return False
    if any('\\' in p or ':' in p or p.endswith(('.', ' ')) for p in path.parts):
        return False
    if any(re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', p, re.I) for p in path.parts):
        return False
    if any(p.startswith('.') and p != '.gitignore' for p in path.parts):
        return False
    if relativo.casefold() == 'static/logo.png':
        return False
    if len(path.parts) == 1:
        return relativo in ARQUIVOS_RAIZ or (path.suffix == '.py' and '.local.' not in relativo)
    return path.parts[0] in ('templates', 'static', 'tests')


def _destino(root, relativo):
    if not _permitido(relativo):
        raise ErroAtualizacao('O pacote contém um caminho de arquivo inválido.')
    root = root.resolve()
    destino = root.joinpath(*PurePosixPath(relativo).parts)
    if not destino.resolve().is_relative_to(root) or destino.is_symlink():
        raise ErroAtualizacao('O destino da atualização aponta para fora da instalação.')
    return destino


def _atomico(path, conteudo):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporario = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        with temporario.open('wb') as arquivo:
            arquivo.write(conteudo)
            arquivo.flush()
            os.fsync(arquivo.fileno())
        os.replace(temporario, path)
    finally:
        temporario.unlink(missing_ok=True)


def _salvar_json(path, dados):
    _atomico(path, (json.dumps(dados, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def _extrair(pacote, pasta):
    vistos = set()
    raiz = None
    tamanho = 0
    arquivos = {}
    with ZipFile(pacote) as archive:
        if len(archive.infolist()) > 3000:
            raise ErroAtualizacao('O pacote possui arquivos demais.')
        for info in archive.infolist():
            nome = info.filename
            partes = nome.rstrip('/').split('/')
            if (nome.startswith('/') or '\\' in nome or any(p in ('', '.', '..') for p in partes)
                    or stat.S_ISLNK(info.external_attr >> 16)):
                raise ErroAtualizacao('O pacote possui caminhos ou links inválidos.')
            if raiz is None:
                raiz = partes[0]
            if partes[0] != raiz:
                raise ErroAtualizacao('O pacote não tem a estrutura de um repositório GitHub.')
            tamanho += info.file_size
            if tamanho > MAX_EXTRAIDO:
                raise ErroAtualizacao('O pacote extraído ultrapassa o tamanho permitido.')
            if info.is_dir() or len(partes) == 1:
                continue
            relativo = '/'.join(partes[1:])
            if not _permitido(relativo):
                continue
            if relativo.casefold() in vistos:
                raise ErroAtualizacao('O pacote possui nomes de arquivos duplicados.')
            vistos.add(relativo.casefold())
            destino = _destino(pasta, relativo)
            destino.parent.mkdir(parents=True, exist_ok=True)
            conteudo = archive.read(info)
            if destino.suffix.casefold() in ('.bat', '.cmd'):
                conteudo = conteudo.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
            if destino.suffix == '.py':
                try:
                    ast.parse(conteudo.decode('utf-8-sig'), filename=relativo)
                except (SyntaxError, UnicodeError):
                    raise ErroAtualizacao(f'O arquivo {relativo} possui erro de sintaxe.') from None
            destino.write_bytes(conteudo)
            arquivos[relativo] = hashlib.sha256(conteudo).hexdigest()
    if not OBRIGATORIOS.issubset(arquivos):
        raise ErroAtualizacao('O pacote está incompleto: faltam arquivos do sistema.')
    return arquivos


def _backup(root, arquivos, anteriores, commit):
    relativos = set(arquivos) | {p for p in anteriores.get('arquivos', {}) if _permitido(p)}
    existentes, novos = [], []
    for relativo in sorted(relativos):
        destino = _destino(root, relativo)
        if destino.exists() and not destino.is_file():
            raise ErroAtualizacao('Um arquivo do sistema foi substituído por uma pasta.')
        (existentes if destino.exists() else novos).append(relativo)
    pasta = root / '.backups'
    pasta.mkdir(exist_ok=True)
    nome = f'atualizacao-{datetime.now():%Y%m%d-%H%M%S}-{commit[:8]}-{uuid.uuid4().hex[:6]}.zip'
    destino = pasta / nome
    with ZipFile(destino, 'w', ZIP_DEFLATED) as archive:
        for relativo in existentes:
            archive.write(_destino(root, relativo), 'arquivos/' + relativo)
        archive.writestr('manifesto.json', json.dumps({
            'existentes': existentes, 'novos': novos, 'estado_anterior': anteriores,
        }, ensure_ascii=False))
    return destino


def _restaurar(root, nome_backup):
    pasta = (root / '.backups').resolve()
    backup = (pasta / nome_backup).resolve()
    if backup.parent != pasta or not backup.name.startswith('atualizacao-'):
        raise FalhaRestauracao('O registro de recuperação não aponta para um backup válido.')
    with ZipFile(backup) as archive:
        manifesto = json.loads(archive.read('manifesto.json'))
        # Valida todos os destinos antes de começar a restauração.
        for relativo in manifesto['existentes'] + manifesto['novos']:
            _destino(root, relativo)
        for relativo in manifesto['existentes']:
            _atomico(_destino(root, relativo), archive.read('arquivos/' + relativo))
        for relativo in manifesto['novos']:
            _destino(root, relativo).unlink(missing_ok=True)
        estado = root / '.runtime' / 'versao.json'
        if manifesto['estado_anterior']:
            _salvar_json(estado, manifesto['estado_anterior'])
        else:
            estado.unlink(missing_ok=True)
    (root / '.runtime' / 'atualizacao-pendente.json').unlink(missing_ok=True)


def recuperar_interrupcao(root, log=print):
    registro = root / '.runtime' / 'atualizacao-pendente.json'
    if registro.exists():
        try:
            _restaurar(root, _ler_json(registro)['backup'])
        except Exception:
            raise FalhaRestauracao('Não foi possível recuperar a atualização interrompida. Confira o backup antes de abrir.') from None
        log('[OK] Versão anterior recuperada após uma atualização interrompida.')


def atualizar(root, preparar=None, cliente=None, log=print):
    """Baixa pelo commit exato e só troca os arquivos após validar o pacote e o ambiente."""
    root = Path(root).resolve()
    recuperar_interrupcao(root, log)
    if (root / '.git').exists():
        log('[OK] Pasta de desenvolvimento: atualização automática não é aplicada aqui.')
        return Resultado()
    temporario = None
    registro = root / '.runtime' / 'atualizacao-pendente.json'
    try:
        config = carregar_configuracao(root)
        if not config.get('ativado', True) or not config.get('repositorio'):
            log('[OK] Atualização automática ainda não configurada ou desativada.')
            return Resultado()
        runtime = root / '.runtime'
        runtime.mkdir(exist_ok=True)
        estado = _ler_json(runtime / 'versao.json')
        cliente = cliente or ClienteGitHub(config['token'])
        log('[..] Verificando atualizações no GitHub...')
        commit = cliente.commit(config['repositorio'], config.get('branch', 'main'))
        if not isinstance(commit, str) or not re.fullmatch('[0-9a-fA-F]{40}', commit):
            raise ErroAtualizacao('O GitHub retornou uma versão inválida.')
        if (estado.get('commit') == commit and estado.get('repositorio') == config['repositorio']
                and estado.get('branch') == config.get('branch', 'main')):
            log('[OK] O sistema já está atualizado.')
            return Resultado(commit=commit)
        temporario = Path(tempfile.mkdtemp(prefix='atualizacao-', dir=runtime))
        pacote = temporario / 'pacote.zip'
        log('[..] Baixando e conferindo a nova versão...')
        cliente.baixar(config['repositorio'], commit, pacote)
        nova = temporario / 'nova'
        nova.mkdir()
        arquivos = _extrair(pacote, nova)
        python = preparar(nova) if preparar else None
        backup = _backup(root, arquivos, estado, commit)
        _salvar_json(registro, {'backup': backup.name})
        for relativo in arquivos:
            _atomico(_destino(root, relativo), _destino(nova, relativo).read_bytes())
        for relativo in estado.get('arquivos', {}):
            if relativo not in arquivos and _permitido(relativo):
                _destino(root, relativo).unlink(missing_ok=True)
        _salvar_json(runtime / 'versao.json', {
            'repositorio': config['repositorio'], 'branch': config.get('branch', 'main'),
            'commit': commit, 'arquivos': arquivos,
        })
        registro.unlink()
        log(f'[OK] Sistema atualizado para {commit[:8]}. Backup anterior preservado.')
        return Resultado(atualizado=True, commit=commit, python=python)
    except Exception as erro:
        if registro.exists():
            try:
                _restaurar(root, _ler_json(registro)['backup'])
            except Exception:
                raise FalhaRestauracao('A restauração não foi concluída. A abertura foi interrompida para preservar a instalação.') from None
        if isinstance(erro, ErroAtualizacao):
            log(f'[AVISO] {erro} Abrindo a versão instalada.')
        else:
            log('[AVISO] Não foi possível atualizar. Abrindo a versão instalada; o backup foi preservado quando necessário.')
        return Resultado()
    finally:
        if temporario is not None:
            # A limpeza nunca pode sair da pasta de trabalho do atualizador.
            runtime = (root / '.runtime').resolve()
            alvo = temporario.resolve()
            if alvo != runtime and alvo.is_relative_to(runtime):
                shutil.rmtree(alvo, ignore_errors=True)
