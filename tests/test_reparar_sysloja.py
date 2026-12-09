"""Reparo com pagamentos legados e gravações que sobrevivem ao rollback."""
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import db
import reparar_sysloja as reparo
from recebimentos import preparar_itens, preparar_recebimentos
from test_recebimentos import BancoMemoria, FORMAS, ITENS


class ReparoSyslojaTest(unittest.TestCase):
    def setUp(self):
        self.banco = BancoMemoria()
        self.addCleanup(self.banco.raw.close)
        conectar = patch.object(db, 'conectar', return_value=self.banco)
        conectar.start()
        self.addCleanup(conectar.stop)
        itens, total = preparar_itens([dict(ITENS[0], preco_unit=30)])
        recebimentos = preparar_recebimentos([{'forma_codigo': 1, 'valor': 30}], total, FORMAS)
        self.venda = db.registrar_venda(itens, recebimentos)[0]
        raw = self.banco.raw
        raw.execute('INSERT INTO sysloja.orcament (NroOrc, TotOrc) VALUES (900030, 0)')
        raw.execute('DELETE FROM sysloja.orcament WHERE NroOrc = 900030')
        for numero, antigo in ((1, 900), (2, 800)):
            raw.execute('''INSERT INTO sysloja.orcament
                (NroOrc, TotOrc, NomUsu, NomeCliente, Obs, NotaFiscal, NroVenCxa, EmVenda)
                VALUES (?, 30, 'PIZZARIA', 'PIZZARIA', ?, 0, 0, 0)''',
                (numero, db._obs_prevenda(1, 'DINHEIRO', 1)))
            raw.execute('''INSERT INTO sysloja.orca_ite
                (NroOrc, Item, CodPro, QntVen, PcoUnt, TotVen) VALUES (?, 1, 101, 1, 30, 30)''', (numero,))
            raw.execute('INSERT INTO sysloja.orca_fpg (NroOrc, FormaRec, ValRec) VALUES (?, 4, ?)', (numero, antigo))
            raw.execute('INSERT INTO sysloja.orca_fpg (NroOrc, FormaRec, ValRec) VALUES (?, 1, 30)', (numero,))
        raw.execute('INSERT INTO sysloja.orca_fpg (NroOrc, FormaRec, ValRec) VALUES (900030, 4, 50)')
        raw.execute('''INSERT INTO vendas (turno_id, total, forma_codigo, forma_pagamento, sysloja_orc)
            VALUES (12, 900, 4, 'PIX', 1)''')
        self.banco.commit()
        self.banco.myisam = True
        self.pasta = tempfile.TemporaryDirectory(prefix='xerem-reparo-')
        self.addCleanup(self.pasta.cleanup)

    def carregar(self):
        cur = self.banco.cursor(dictionary=True)
        try:
            return reparo.carregar_dados(cur, 1, self.venda)
        finally:
            cur.close()

    def nativas(self):
        return {nome: self.banco.raw.execute(f'SELECT * FROM sysloja.{nome} ORDER BY 1').fetchall()
                for nome in reparo.TABELAS}

    def test_auditoria_nao_modifica_dados_e_distingue_recebimentos_antigos(self):
        antes = self.nativas()
        dados = self.carregar()
        plano = reparo.montar_plano(dados)
        self.assertEqual(plano['pre_vendas_a_retirar'], [1, 2])
        self.assertEqual([r['id'] for r in plano['recebimentos_atuais_a_retirar']], [2, 4])
        self.assertEqual(plano['recebimentos_historicos_preservados'], 2)
        self.assertEqual(plano['vendas_locais_preservadas'], 1)
        self.assertEqual(plano['numeracao'], {'proximo': 900031, 'minimo': 900031})
        self.assertEqual(self.nativas(), antes)
        self.assertEqual(list(Path(self.pasta.name).iterdir()), [])

    def test_reparo_preserva_historico_e_permite_um_unico_envio_novo(self):
        dados = self.carregar()
        vendas_antes = self.banco.raw.execute('SELECT * FROM vendas ORDER BY id').fetchall()
        arquivo, _ = reparo.executar_reparo(self.banco, dados, reparo.assinatura(dados), self.pasta.name)
        self.assertTrue(arquivo.exists())
        self.assertEqual(self.banco.raw.execute('SELECT COUNT(*) FROM sysloja.orcament').fetchall(), [(0,)])
        self.assertEqual(self.banco.raw.execute('SELECT COUNT(*) FROM sysloja.orca_ite').fetchall(), [(0,)])
        self.assertEqual(self.banco.raw.execute('SELECT Id, NroOrc, FormaRec, ValRec FROM sysloja.orca_fpg ORDER BY Id').fetchall(),
                         [(1, 1, 4, 900), (3, 2, 4, 800), (5, 900030, 4, 50)])
        self.assertEqual(self.banco.raw.execute('SELECT * FROM vendas ORDER BY id').fetchall(), vendas_antes)
        enviado = db.enviar_prevendas(1)[0]
        self.assertEqual(enviado['nro_orc'], 900031)
        self.assertEqual(self.banco.raw.execute('SELECT FormaRec, ValRec FROM sysloja.orca_fpg WHERE NroOrc = 900031').fetchall(), [(1, 30)])
        self.assertEqual(db.enviar_prevendas(1), [])

    def test_aplicacao_exige_confirmacao_do_plano(self):
        dados = self.carregar()
        antes = self.nativas()
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'Confirmação diferente'):
            reparo.executar_reparo(self.banco, dados, 'errada', self.pasta.name)
        self.assertEqual(self.nativas(), antes)
        self.assertEqual(list(Path(self.pasta.name).iterdir()), [])

    def test_mudanca_depois_da_auditoria_bloqueia_antes_de_remover(self):
        dados = self.carregar()
        self.banco.raw.execute('UPDATE sysloja.orcament SET CodCli = 123 WHERE NroOrc = 1')
        self.banco.commit()
        antes = self.nativas()
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'dados mudaram'):
            reparo.executar_reparo(self.banco, dados, reparo.assinatura(dados), self.pasta.name)
        self.assertEqual(self.nativas(), antes)
        self.assertEqual(list(Path(self.pasta.name).iterdir()), [])

    def test_sem_backup_nao_remove_nada(self):
        dados = self.carregar()
        antes = self.nativas()
        with patch.object(reparo, 'salvar_backup', side_effect=OSError('Sem espaço')):
            with self.assertRaises(OSError):
                reparo.executar_reparo(self.banco, dados, reparo.assinatura(dados), self.pasta.name)
        self.assertEqual(self.nativas(), antes)

    def test_falha_myisam_pode_ser_restaurada_a_partir_do_backup(self):
        dados = self.carregar()
        antes = self.nativas()
        self.banco.falhar_operacao = 'DELETE FROM `sysloja`.`orca_ite`'
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'remoções parciais'):
            reparo.executar_reparo(self.banco, dados, reparo.assinatura(dados), self.pasta.name)
        self.assertNotEqual(self.nativas(), antes)
        arquivo = next(Path(self.pasta.name).glob('*.json'))
        reparo.restaurar_backup(self.banco, arquivo, reparo.assinatura(dados), aplicar=True)
        self.assertEqual(self.nativas(), antes)
        # Uma restauração repetida também não duplica registros.
        reparo.restaurar_backup(self.banco, arquivo, reparo.assinatura(dados), aplicar=True)
        self.assertEqual(self.nativas(), antes)

    def test_restauracao_bloqueia_se_venda_ja_foi_enviada(self):
        dados = self.carregar()
        arquivo, _ = reparo.executar_reparo(self.banco, dados, reparo.assinatura(dados), self.pasta.name)
        db.enviar_prevendas(1)
        antes = self.nativas()
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'já foi enviada'):
            reparo.restaurar_backup(self.banco, arquivo, reparo.assinatura(dados), aplicar=True)
        self.assertEqual(self.nativas(), antes)

    def test_restauracao_nao_sobrescreve_alteracao_externa(self):
        dados = self.carregar()
        arquivo, _ = reparo.executar_reparo(self.banco, dados, reparo.assinatura(dados), self.pasta.name)
        self.banco.raw.execute('UPDATE sysloja.orca_fpg SET ValRec = 901 WHERE Id = 1')
        self.banco.commit()
        antes = self.nativas()
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'mudou fora do reparo'):
            reparo.restaurar_backup(self.banco, arquivo, reparo.assinatura(dados), aplicar=True)
        self.assertEqual(self.nativas(), antes)

    def test_nota_fiscal_venda_ou_uso_em_andamento_bloqueia(self):
        for campo in ('NotaFiscal', 'NroVenCxa', 'EmVenda'):
            dados = self.carregar()
            dados['registros'][0]['orcament'][campo] = 1
            with self.subTest(campo=campo), self.assertRaisesRegex(reparo.ReparoBloqueado, 'nota fiscal, venda ou atendimento'):
                reparo.montar_plano(dados)

    def test_campos_fiscais_ausentes_e_cliente_vinculado_bloqueiam(self):
        dados = self.carregar()
        del dados['registros'][0]['orcament']['NotaFiscal']
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'estrutura insuficiente'):
            reparo.montar_plano(dados)
        dados = self.carregar()
        dados['registros'][0]['orcament']['CodCli'] = 123
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'cliente cadastrado'):
            reparo.montar_plano(dados)

    def test_cli_sem_aplicar_executa_somente_auditoria(self):
        antes = self.nativas()
        with patch('mysql.connector.connect', return_value=self.banco), \
                patch('sys.argv', ['reparar_sysloja.py', '--turno', '1', '--venda', str(self.venda)]), \
                patch('builtins.print') as saida, \
                patch.object(reparo, 'executar_reparo', side_effect=AssertionError('Aplicação proibida na auditoria')):
            self.assertEqual(reparo.main(), 0)
        self.assertEqual(self.nativas(), antes)
        self.assertTrue(any('SOMENTE AUDITORIA' in str(c) for c in saida.call_args_list))

    def test_recebimento_atual_ambiguo_ou_mais_antigo_bloqueia(self):
        dados = self.carregar()
        duplicado = deepcopy(dados['registros'][0]['orca_fpg'][-1])
        duplicado['Id'] = 100
        dados['registros'][0]['orca_fpg'].append(duplicado)
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'um único recebimento atual'):
            reparo.montar_plano(dados)
        dados = self.carregar()
        dados['registros'][0]['orca_fpg'][0]['Id'] = 100
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'último registro único'):
            reparo.montar_plano(dados)

    def test_outro_pedido_nao_e_removido_por_valor_igual(self):
        dados = self.carregar()
        dados['registros'][0]['orca_ite'][0]['CodPro'] = 999
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'produtos|Produtos'):
            reparo.montar_plano(dados)

    def test_duas_vendas_locais_iguais_exigem_conferencia_manual(self):
        dados = self.carregar()
        outra = deepcopy(dados['pendentes'][0])
        outra['venda']['id'] = 999
        dados['pendentes'].append(outra)
        with self.assertRaisesRegex(reparo.ReparoBloqueado, 'mais de uma venda pendente'):
            reparo.montar_plano(dados)

    def test_backup_preserva_tipos_de_dados_do_mysql(self):
        valores = [Decimal('46.48'), date(2026, 12, 8), datetime(2026, 12, 8, 21, 15, 17),
                   time(21, 15, 17), timedelta(days=-1, seconds=1, microseconds=5), b'\x00\xff']
        convertido = json.loads(json.dumps(valores, default=reparo.codificar), object_hook=reparo.decodificar)
        self.assertEqual(convertido, valores)


if __name__ == '__main__':
    unittest.main()
