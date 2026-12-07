"""Configura uma instalação sem expor o token na linha de comando ou no Git."""
from getpass import getpass
import json
from pathlib import Path
import re
from urllib.parse import urlparse


def main():
    root = Path(__file__).resolve().parent
    print('Configuração de atualização do Empório do Xerém')
    repositorio = input('Repositório (usuario/nome ou link do GitHub): ').strip()
    if repositorio.startswith('https://github.com/'):
        repositorio = urlparse(repositorio).path.strip('/').removesuffix('.git')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repositorio):
        print('Repositório inválido. Use usuario/nome-do-projeto.')
        return 1
    branch = input('Branch [main]: ').strip() or 'main'
    print('Repositório público: deixe o token vazio.')
    print('Repositório privado: use um token com acesso somente a este repositório e Contents: Read-only.')
    token = getpass('Token de leitura do GitHub (não aparece ao digitar): ').strip()
    dados = {'repositorio': repositorio, 'branch': branch, 'ativado': True}
    if token:
        dados['token'] = token
    with (root / 'atualizacao.local.json').open('w', encoding='utf-8') as arquivo:
        json.dump(dados, arquivo, ensure_ascii=False, indent=2)
        arquivo.write('\n')
    print('Configuração salva neste computador. O token não será enviado ao repositório.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
