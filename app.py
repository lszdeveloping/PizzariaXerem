"""Sistema de vendas do Empório do Xerém — roda no navegador via Flask."""
import os
import uuid

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for

import db
from config import APP_SECRET_KEY
from recebimentos import preparar_itens, preparar_recebimentos

app = Flask(__name__)
app.secret_key = APP_SECRET_KEY


@app.context_processor
def _logo_disponivel():
    """Navbar usa static/logo.png automaticamente quando o arquivo existir."""
    return {'logo': os.path.exists(os.path.join(app.static_folder, 'logo.png'))}

@app.route('/')
def vendas():
    return render_template('vendas.html', formas=db.listar_formas_pagamento(),
                           turno=db.turno_aberto(),
                           turno_msg=session.pop('turno_msg', None),
                           turno_erro=session.pop('turno_erro', None))


@app.get('/api/health')
def api_health():
    return jsonify({'sistema': 'pizzaria_xerem', 'status': 'ok'})


@app.route('/turno/abrir', methods=['POST'])
def turno_abrir():
    operador = (request.form.get('operador') or '').strip()
    if not operador:
        session['turno_erro'] = 'Informe o nome do operador.'
        return redirect(url_for('vendas'))
    turno, erro = db.abrir_turno(operador)
    if erro:
        session['turno_erro'] = erro
    else:
        session['turno_msg'] = f"Turno #{turno['id']:05d} aberto. Boas vendas, {operador}!"
    return redirect(url_for('vendas'))


@app.route('/turno/fechar', methods=['POST'])
def turno_fechar():
    turno_id = db.fechar_turno()
    if turno_id:
        return redirect(url_for('resumo', turno=turno_id))
    return redirect(url_for('resumo'))


@app.route('/pagamentos', methods=['GET', 'POST'])
def pagamentos():
    if request.method == 'POST':
        descricao = (request.form.get('descricao') or '').strip()
        try:
            valor = float((request.form.get('valor') or '').replace(',', '.'))
        except ValueError:
            valor = 0
        if not descricao or valor <= 0:
            session['pag_erro'] = 'Preencha a descrição e um valor maior que zero.'
        else:
            ok, erro = db.registrar_pagamento(descricao, valor)
            session['pag_msg' if ok else 'pag_erro'] = erro or 'Pagamento registrado.'
        return redirect(url_for('pagamentos'))
    turno = db.turno_aberto()
    lista = db.listar_pagamentos(turno['id']) if turno else []
    return render_template('pagamentos.html', turno=turno, pagamentos=lista,
                           total=sum(p['valor'] for p in lista),
                           msg=session.pop('pag_msg', None),
                           msg_erro=session.pop('pag_erro', None))


@app.route('/pagamentos/<int:pagamento_id>/excluir', methods=['POST'])
def pagamento_excluir(pagamento_id):
    ok, erro = db.excluir_pagamento(pagamento_id)
    session['pag_msg' if ok else 'pag_erro'] = erro or 'Pagamento excluído.'
    return redirect(url_for('pagamentos'))


@app.route('/pedidos')
def pedidos():
    turno, lista = db.listar_pedidos()
    return render_template('pedidos.html', turno=turno, pedidos=lista,
                           status_opcoes=db.STATUS_PEDIDO,
                           msg=session.pop('ped_msg', None),
                           msg_erro=session.pop('ped_erro', None))


@app.route('/pedidos/<int:venda_id>', methods=['POST'])
def pedido_atualizar(venda_id):
    ok, erro = db.atualizar_pedido(
        venda_id,
        (request.form.get('cliente_nome') or '').strip(),
        (request.form.get('cliente_zap') or '').strip(),
        (request.form.get('endereco') or '').strip(),
        request.form.get('status') or '',
        (request.form.get('observacao') or '').strip()[:255],
    )
    session['ped_msg' if ok else 'ped_erro'] = erro or f'Pedido #{venda_id} atualizado.'
    if ok and request.form.get('acao') == 'imprimir':
        return redirect(url_for('pedido_notinha', venda_id=venda_id))
    return redirect(url_for('pedidos'))


@app.route('/pedidos/<int:venda_id>/notinha')
def pedido_notinha(venda_id):
    pedido = db.buscar_pedido(venda_id)
    if pedido is None:
        abort(404)
    return render_template('notinha.html', pedido=pedido)


@app.route('/monitor')
def monitor():
    return render_template('monitor.html')


@app.route('/api/monitor')
def api_monitor():
    return jsonify(db.pedidos_monitor())


@app.route('/resumo')
def resumo():
    turno_id = request.args.get('turno', type=int)
    dados = db.resumo_turno(turno_id)
    return render_template('resumo.html', dados=dados, turnos=db.listar_turnos())


@app.route('/api/produtos')
def api_produtos():
    return jsonify(db.listar_produtos())


@app.route('/api/vendas', methods=['POST'])
def api_registrar_venda():
    dados = request.get_json(silent=True) or {}
    if not isinstance(dados, dict):
        return jsonify({'erro': 'Dados da venda inválidos.'}), 400
    try:
        itens, total = preparar_itens(dados.get('itens'))
        recebimentos = dados.get('recebimentos')
        # Uma tela aberta antes da atualização ainda pode enviar uma única forma.
        if recebimentos is None:
            recebimentos = [{'forma_codigo': dados.get('forma_codigo'), 'valor': total}]
        recebimentos = preparar_recebimentos(recebimentos, total, db.listar_formas_pagamento())
        observacao = dados.get('observacao')
        if observacao is not None and (not isinstance(observacao, str) or len(observacao) > 255):
            raise ValueError('A observação deve ter no máximo 255 caracteres.')
        venda_id, total = db.registrar_venda(itens, recebimentos, observacao)
    except ValueError as e:
        return jsonify({'erro': str(e)}), 400
    return jsonify({'venda_id': venda_id, 'total': float(total)})


@app.route('/relatorio')
def relatorio():
    dados = db.relatorio_vendas(request.args.get('turno', type=int))
    return render_template('relatorio.html', turnos=db.listar_turnos(), **dados)


@app.route('/dashboard')
def dashboard():
    return render_template('dashboard.html')


@app.route('/api/dashboard')
def api_dashboard():
    dias = request.args.get('dias', default=30, type=int)
    return jsonify(db.dados_dashboard(dias))


@app.route('/cadastro')
def cadastro():
    return render_template('cadastro.html', secoes=db.listar_cadastro(),
                           msg=session.pop('cad_msg', None),
                           msg_erro=session.pop('cad_erro', None))


@app.route('/cadastro/secoes', methods=['POST'])
def cadastro_criar_secao():
    nome = (request.form.get('nome') or '').strip()
    if not nome:
        session['cad_erro'] = 'Nome da seção vazio.'
    else:
        try:
            db.criar_secao(nome)
            session['cad_msg'] = f'Seção "{nome}" criada.'
        except Exception:
            session['cad_erro'] = f'Seção "{nome}" já existe.'
    return redirect(url_for('cadastro'))


@app.route('/cadastro/secoes/<int:secao_id>/excluir', methods=['POST'])
def cadastro_excluir_secao(secao_id):
    db.excluir_secao(secao_id)
    session['cad_msg'] = 'Seção excluída.'
    return redirect(url_for('cadastro'))


@app.route('/cadastro/itens', methods=['POST'])
def cadastro_adicionar_item():
    try:
        secao_id = int(request.form.get('secao_id'))
        codpro = int(request.form.get('codpro'))
    except (TypeError, ValueError):
        session['cad_erro'] = 'Informe o código do produto.'
        return redirect(url_for('cadastro'))
    ok, mensagem = db.adicionar_item(secao_id, codpro)
    session['cad_msg' if ok else 'cad_erro'] = mensagem
    return redirect(url_for('cadastro'))


@app.route('/cadastro/itens/<int:item_id>/excluir', methods=['POST'])
def cadastro_remover_item(item_id):
    db.remover_item(item_id)
    session['cad_msg'] = 'Item removido.'
    return redirect(url_for('cadastro'))


@app.route('/api/produto/<int:codpro>')
def api_produto(codpro):
    produto = db.buscar_produto_sysloja(codpro)
    if produto is None:
        return jsonify({'erro': 'não encontrado'}), 404
    return jsonify(produto)


@app.route('/admin')
def admin():
    dados = db.relatorio_vendas(request.args.get('turno', type=int))
    turno = dados['turno']
    # Token de uso único: impede reenvio por F5/duplo-clique/aba duplicada
    token_envio = str(uuid.uuid4())
    session['token_envio'] = token_envio
    return render_template('admin.html', turnos=db.listar_turnos(),
                           excluida=request.args.get('excluida'),
                           pendentes=db.pendentes_envio(turno['id']) if turno else [],
                           token_envio=token_envio,
                           erro_envio=session.pop('erro_envio', None),
                           enviados=session.pop('enviados', None), **dados)


@app.route('/admin/enviar', methods=['POST'])
def admin_enviar():
    turno_id = request.form.get('turno', type=int)
    if not turno_id:
        return redirect(url_for('admin'))
    # Consome o token: segunda submissão do mesmo formulário é recusada
    if request.form.get('token') != session.pop('token_envio', None):
        session['erro_envio'] = 'Envio já processado ou página desatualizada — confira abaixo antes de tentar de novo.'
        return redirect(url_for('admin', turno=turno_id))
    try:
        session['enviados'] = db.enviar_prevendas(turno_id)
    except ValueError as erro:
        session['erro_envio'] = str(erro)
    return redirect(url_for('admin', turno=turno_id))


@app.route('/admin/vendas/<int:venda_id>/excluir', methods=['POST'])
def admin_excluir_venda(venda_id):
    db.excluir_venda(venda_id)
    return redirect(url_for('admin',
                            turno=request.form.get('turno', type=int),
                            excluida=venda_id))


if __name__ == '__main__':
    db.criar_banco_vendas()
    app.run(host='0.0.0.0', port=5001, debug=False)
