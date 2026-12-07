import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request
from zipfile import ZipFile

import atualizador as update
import iniciar


SHA = 'b' * 40
BASE = {name: b'# versao nova\n' if name.endswith('.py') else b'conteudo novo\n'
        for name in update.OBRIGATORIOS}
BASE['requirements.txt'] = b'flask>=3.0\nmysql-connector-python>=9.0\n'
BASE['templates/vendas.html'] = b'<h1>Vendas novas</h1>\n'
BASE['atualizacao.json'] = b'{"repositorio": "exemplo/pizzaria", "branch": "main"}\n'


class ClienteTeste:
    def __init__(self, arquivos=None, sha=SHA, extras=None):
        self.arquivos = BASE.copy() if arquivos is None else arquivos
        self.sha = sha
        self.extras = extras or {}
        self.consultas = 0
        self.downloads = 0

    def commit(self, repo, branch):
        self.consultas += 1
        return self.sha

    def baixar(self, repo, sha, destino):
        self.downloads += 1
        with ZipFile(destino, 'w') as archive:
            for name, data in self.arquivos.items():
                archive.writestr('repo-commit/' + name, data)
            for name, data in self.extras.items():
                archive.writestr(name, data)


class AtualizadorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='xerem-test-update-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in BASE:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'# versao antiga\n' if name.endswith('.py') else b'conteudo antigo\n')
        self.configurar()
        self.log = []

    def configurar(self, **kwargs):
        data = {'repositorio': 'exemplo/pizzaria', 'branch': 'main', 'ativado': True}
        data.update(kwargs)
        (self.root / 'atualizacao.json').write_text(json.dumps(data), encoding='utf-8')

    def atualizar(self, cliente=None, **kwargs):
        return update.atualizar(self.root, cliente=cliente or ClienteTeste(), log=self.log.append, **kwargs)

    def estado(self):
        return json.loads((self.root / '.runtime/versao.json').read_text(encoding='utf-8'))

    def test_baixa_aplica_cria_backup_e_registra_commit(self):
        resultado = self.atualizar()
        self.assertTrue(resultado.atualizado)
        self.assertEqual((self.root / 'app.py').read_bytes(), BASE['app.py'])
        self.assertEqual(self.estado()['commit'], SHA)
        backups = list((self.root / '.backups').glob('*.zip'))
        self.assertEqual(len(backups), 1)
        with ZipFile(backups[0]) as archive:
            self.assertEqual(archive.read('arquivos/app.py'), b'# versao antiga\n')
        self.assertFalse((self.root / '.runtime/atualizacao-pendente.json').exists())

    def test_mesmo_commit_nao_baixa_nem_instala_novamente(self):
        cliente = ClienteTeste()
        preparar = Mock(return_value=Path('python-novo'))
        self.atualizar(cliente, preparar=preparar)
        resultado = self.atualizar(cliente, preparar=preparar)
        self.assertFalse(resultado.atualizado)
        self.assertEqual(cliente.downloads, 1)
        self.assertEqual(preparar.call_count, 1)

    def test_falta_de_rede_preserva_versao(self):
        cliente = Mock()
        cliente.commit.side_effect = update.ErroAtualizacao('Sem conexão com o GitHub.')
        self.assertFalse(self.atualizar(cliente).atualizado)
        self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')
        self.assertFalse((self.root / '.runtime/versao.json').exists())

    def test_pasta_git_nao_e_sobrescrita(self):
        (self.root / '.git').mkdir()
        cliente = Mock()
        self.assertFalse(self.atualizar(cliente).atualizado)
        cliente.commit.assert_not_called()

    def test_desativado_ou_sem_repositorio_nao_consulta(self):
        for config in ({'ativado': False}, {'repositorio': ''}):
            self.configurar(**config)
            cliente = Mock()
            self.assertFalse(self.atualizar(cliente).atualizado)
            cliente.commit.assert_not_called()

    def test_configuracao_local_e_variavel_de_ambiente(self):
        (self.root / 'atualizacao.local.json').write_text(
            json.dumps({'repositorio': 'outro/privado', 'token': 'token-local-de-teste'}))
        with patch.dict('os.environ', {'PIZZARIA_GITHUB_TOKEN': 'token-ambiente-de-teste'}):
            config = update.carregar_configuracao(self.root)
        self.assertEqual(config['repositorio'], 'outro/privado')
        self.assertEqual(config['token'], 'token-ambiente-de-teste')

    def test_credenciais_logo_e_dados_locais_nao_sao_substituidos(self):
        locais = {'config.local.json': b'{"password":"segredo-local-de-teste"}',
                  'atualizacao.local.json': b'{"token":"token-local-de-teste"}',
                  '.env': b'TOKEN=local', 'static/logo.png': b'logo-local',
                  'meus_dados.db': b'dados locais'}
        for name, data in locais.items():
            (self.root / name).write_bytes(data)
        arquivos = {**BASE, **{name: b'sobrescrever' for name in locais}}
        self.assertTrue(self.atualizar(ClienteTeste(arquivos)).atualizado)
        for name, data in locais.items():
            self.assertEqual((self.root / name).read_bytes(), data)

    def test_pacote_incompleto_nao_altera_instalacao(self):
        self.assertFalse(self.atualizar(ClienteTeste({'app.py': b'# nova\n'})).atualizado)
        self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')

    def test_erro_python_nao_altera_instalacao(self):
        self.assertFalse(self.atualizar(ClienteTeste({**BASE, 'db.py': b'def quebrado(\n'})).atualizado)
        self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')

    def test_zip_corrompido_nao_altera_instalacao(self):
        cliente = ClienteTeste()
        cliente.baixar = lambda repo, sha, destino: destino.write_bytes(b'zip invalido')
        self.assertFalse(self.atualizar(cliente).atualizado)
        self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')

    def test_bloqueia_caminhos_que_escapam_da_pasta(self):
        for name in ('repo-commit/../fora.txt', '/fora.txt', 'repo-commit/../../fora.txt',
                     'repo-commit\\..\\fora.txt'):
            with self.subTest(name=name):
                self.assertFalse(self.atualizar(ClienteTeste(extras={name: b'fora'})).atualizado)
                self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')

    def test_bloqueia_nomes_duplicados_no_windows(self):
        self.assertFalse(self.atualizar(ClienteTeste({**BASE, 'APP.py': b'# outra\n'})).atualizado)

    def test_limita_tamanho_extraido(self):
        with patch.object(update, 'MAX_EXTRAIDO', 10):
            self.assertFalse(self.atualizar().atualizado)

    def test_commit_invalido_nao_vai_para_url(self):
        cliente = ClienteTeste(sha='branch/../qualquer')
        self.assertFalse(self.atualizar(cliente).atualizado)
        self.assertEqual(cliente.downloads, 0)

    def test_falha_na_preparacao_de_dependencias_preserva_instalacao(self):
        preparar = Mock(side_effect=subprocess.CalledProcessError(1, ['pip']))
        self.assertFalse(self.atualizar(preparar=preparar).atualizado)
        self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')
        self.assertFalse((self.root / '.runtime/versao.json').exists())

    def test_falha_ao_copiar_restaura_todos_os_arquivos(self):
        atomico = update._atomico
        falhou = False

        def falhar(path, data):
            nonlocal falhou
            if path == self.root / 'db.py' and data == BASE['db.py'] and not falhou:
                falhou = True
                raise PermissionError('Arquivo em uso')
            atomico(path, data)

        with patch.object(update, '_atomico', side_effect=falhar):
            self.assertFalse(self.atualizar().atualizado)
        self.assertTrue(falhou)
        self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')
        self.assertEqual((self.root / 'db.py').read_bytes(), b'# versao antiga\n')
        self.assertFalse((self.root / '.runtime/versao.json').exists())

    def test_remove_apenas_arquivos_gerenciados_que_sairam_do_repositorio(self):
        antigo = self.root / 'modulo_antigo.py'
        antigo.write_text('# modulo antigo\n')
        (self.root / 'anotacoes.txt').write_text('manter')
        runtime = self.root / '.runtime'
        runtime.mkdir()
        (runtime / 'versao.json').write_text(json.dumps({'commit': 'a' * 40,
            'arquivos': {'modulo_antigo.py': hashlib.sha256(antigo.read_bytes()).hexdigest()}}))
        self.assertTrue(self.atualizar().atualizado)
        self.assertFalse(antigo.exists())
        self.assertEqual((self.root / 'anotacoes.txt').read_text(), 'manter')

    def test_recupera_interrupcao_na_abertura_seguinte(self):
        runtime = self.root / '.runtime'
        runtime.mkdir()
        arquivos = {**{name: 'hash' for name in BASE}, 'novo.py': 'hash'}
        backup = update._backup(self.root, arquivos, {}, SHA)
        update._salvar_json(runtime / 'atualizacao-pendente.json', {'backup': backup.name})
        (self.root / 'app.py').write_text('# arquivo trocado antes de faltar energia\n')
        (self.root / 'novo.py').write_text('# criado antes da interrupcao\n')
        update.recuperar_interrupcao(self.root, self.log.append)
        self.assertEqual((self.root / 'app.py').read_bytes(), b'# versao antiga\n')
        self.assertFalse((self.root / 'novo.py').exists())
        self.assertFalse((runtime / 'atualizacao-pendente.json').exists())

    def test_bloqueia_abertura_quando_nao_consegue_restaurar(self):
        runtime = self.root / '.runtime'
        runtime.mkdir()
        (runtime / 'atualizacao-pendente.json').write_text('{"backup":"inexistente.zip"}')
        with self.assertRaises(update.FalhaRestauracao):
            self.atualizar()

    def test_nao_envia_token_ao_host_de_redirecionamento(self):
        request = Request('https://api.github.com/repos/exemplo/projeto/zipball/' + SHA,
                          headers={'Authorization': 'Bearer segredo-de-teste'})
        redirected = update.RedirecionamentoGitHub().redirect_request(
            request, None, 302, 'Found', {}, 'https://codeload.github.com/exemplo/projeto/legacy.zip/' + SHA)
        self.assertIsNone(redirected.get_header('Authorization'))
        with self.assertRaises(update.ErroAtualizacao):
            update.RedirecionamentoGitHub().redirect_request(
                request, None, 302, 'Found', {}, 'https://outro-site.example/arquivo.zip')

    def test_erro_de_autenticacao_nao_expoe_token(self):
        cliente = update.ClienteGitHub('segredo-que-nao-deve-aparecer')
        cliente.opener = Mock()
        cliente.opener.open.side_effect = HTTPError(
            'https://api.github.com/?token=segredo-que-nao-deve-aparecer', 401, 'Unauthorized', {}, None)
        self.assertFalse(self.atualizar(cliente).atualizado)
        self.assertNotIn('segredo-que-nao-deve-aparecer', '\n'.join(self.log))

    def test_consulta_somente_o_sha_sem_baixar_diffs(self):
        cliente = update.ClienteGitHub()
        cliente.opener = Mock()
        cliente.opener.open.return_value = BytesIO(SHA.encode())
        self.assertEqual(cliente.commit('exemplo/pizzaria', 'main'), SHA)
        req = cliente.opener.open.call_args.args[0]
        self.assertEqual(req.get_header('Accept'), 'application/vnd.github.sha')

    def test_configuracao_invalida_nao_expoe_seu_conteudo(self):
        (self.root / 'atualizacao.local.json').write_text('{"token":"segredo-incompleto')
        self.assertFalse(self.atualizar().atualizado)
        self.assertNotIn('segredo-incompleto', '\n'.join(self.log))


class InicializacaoTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='xerem-test-start-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_janela_ja_aberta_nao_atualiza(self):
        with patch.object(iniciar, 'sistema_aberto', return_value=True), \
             patch.object(iniciar, 'atualizar') as atualizar, \
             patch.object(iniciar.webbrowser, 'open') as navegador:
            self.assertEqual(iniciar.main(self.root), 0)
            atualizar.assert_not_called()
            navegador.assert_called_once()

    def test_outra_aplicacao_na_porta_nao_inicia_atualizacao(self):
        with patch.object(iniciar, 'sistema_aberto', return_value=False), \
             patch.object(iniciar, 'porta_ocupada', return_value=True), \
             patch.object(iniciar, 'atualizar') as atualizar:
            self.assertEqual(iniciar.main(self.root), 1)
            atualizar.assert_not_called()

    def test_trava_impede_duas_inicializacoes_simultaneas(self):
        with iniciar.trava_inicializacao(self.root):
            with self.assertRaises(OSError):
                with iniciar.trava_inicializacao(self.root):
                    self.fail('A segunda inicialização não poderia obter a trava')

    def test_preserva_configuracao_antiga_uma_unica_vez(self):
        (self.root / 'config.py').write_text(
            "DB_CONFIG = {'host': 'servidor-teste', 'user': 'usuario-teste', 'password': 'senha-ficticia'}\n"
            "DB_SYSLOJA = 'origem_teste'\nDB_PIZZARIA = 'vendas_teste'\n")
        iniciar.preservar_configuracao(self.root)
        path = self.root / 'config.local.json'
        anterior = path.read_bytes()
        dados = json.loads(anterior)
        self.assertEqual(dados['DB_CONFIG']['password'], 'senha-ficticia')
        self.assertTrue(dados['APP_SECRET_KEY'])
        (self.root / 'config.py').write_text('# novo config sem credenciais\n')
        iniciar.preservar_configuracao(self.root)
        self.assertEqual(path.read_bytes(), anterior)

    def test_falha_no_pip_nao_marca_ambiente_como_pronto(self):
        (self.root / 'requirements.txt').write_text('flask>=3.0\n')
        with patch.object(iniciar.venv.EnvBuilder, 'create'), \
             patch.object(iniciar.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['pip'])):
            with self.assertRaises(subprocess.CalledProcessError):
                iniciar.preparar_ambiente(self.root, self.root, log=lambda _: None)
        self.assertEqual(list((self.root / '.runtime').rglob('pronto')), [])

    def test_inicia_o_app_com_o_ambiente_preparado(self):
        (self.root / 'config.local.json').write_text('{}')
        processo = Mock()
        processo.poll.return_value = None
        processo.wait.return_value = 0
        python = self.root / 'python-do-ambiente.exe'
        with patch.object(iniciar, 'sistema_aberto', side_effect=[False, False, True]), \
             patch.object(iniciar, 'porta_ocupada', return_value=False), \
             patch.object(iniciar, 'atualizar', return_value=update.Resultado(python=python)), \
             patch.object(iniciar.subprocess, 'Popen', return_value=processo) as popen, \
             patch.object(iniciar.webbrowser, 'open'):
            self.assertEqual(iniciar.main(self.root), 0)
        self.assertEqual(popen.call_args.args[0], [str(python), '-u', str(self.root / 'app.py')])


if __name__ == '__main__':
    unittest.main()
