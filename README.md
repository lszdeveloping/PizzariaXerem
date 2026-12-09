# Sistema de vendas do Empório do Xerém

PDV em Flask e MySQL, com pedidos da cozinha, turnos, pagamentos divididos e integração de pré-vendas com o SysLoja.

## Atualização pelo GitHub

Depois da configuração inicial, o computador da pizzaria verifica a branch configurada sempre que o programa é iniciado. Se houver um commit diferente, baixa os arquivos, valida o pacote, prepara as dependências e guarda um backup antes de aplicar. Não é necessário instalar Git no computador da pizzaria.

Um `commit` feito somente no seu computador ainda não está disponível para a pizzaria. É preciso enviar com `git push`.

## Repositório do programa

O código fica em [lszdeveloping/PizzariaXerem](https://github.com/lszdeveloping/PizzariaXerem), na branch `main`. O arquivo `atualizacao.json` já aponta para esse endereço:

```json
{
  "repositorio": "lszdeveloping/PizzariaXerem",
  "branch": "main",
  "ativado": true
}
```

Na pasta de desenvolvimento, o remote `origin` está configurado. Para enviar alterações seguintes:

```powershell
git add .
git commit -m "Descreva a alteração"
git push
```

As pastas com `.git` são tratadas como desenvolvimento e não são sobrescritas pelo atualizador. O Git ignora credenciais locais, tokens, backups, ambientes Python, logs e arquivos de banco de dados.

## Configurar o computador da pizzaria uma vez

1. Instale Python 3.10 ou superior; a versão 3.12 é usada nos testes. Marque a opção de adicioná-lo ao PATH.
2. Copie a instalação atualizada para a pizzaria, sem a pasta `.git`. Essa é a transferência inicial; as próximas versões vêm pelo GitHub.
3. Mantenha `config.local.json` nesse computador com os dados corretos do MySQL. Ele não vai para o GitHub. Para uma instalação nova, copie `config.exemplo.json` para `config.local.json` e preencha os valores. O iniciador também preserva configurações de instalações antigas quando elas ainda estão no formato original de `config.py`.
4. O repositório atual é público e já está configurado; não é necessário informar token. Se o repositório mudar ou passar a privado, execute `python configurar_atualizacao.py`, informe o repositório e a branch. Para repositório privado, use um token restrito ao repositório, com **Contents: Read-only**. O token é digitado sem aparecer na tela e fica em `atualizacao.local.json`, ignorado pelo Git. Também é possível usar a variável de ambiente `PIZZARIA_GITHUB_TOKEN`.
5. Abra `Iniciar Sistema.bat`. A primeira execução precisa de internet para instalar as dependências. Deixe a janela do servidor aberta enquanto usa o sistema.

As formas de pagamento, vendas e pedidos continuam no MySQL. Configurações locais e `static/logo.png` são preservados nas atualizações.

## Abertura e recuperação

Se o servidor já estiver aberto, o iniciador apenas abre o navegador; nenhum arquivo é atualizado durante o atendimento. Para buscar uma versão nova, encerre o servidor e abra o programa novamente.

Se a consulta ao GitHub ou a preparação da atualização falhar, os arquivos da versão instalada são mantidos. Com o ambiente já preparado, ela pode iniciar sem internet, desde que o MySQL esteja acessível.

Backups dos arquivos anteriores ficam em `.backups/atualizacao-*.zip`. Uma falha durante a cópia restaura esses arquivos. Se houver interrupção de energia durante a aplicação, a próxima abertura tenta recuperar a versão anterior antes de continuar. Se a recuperação falhar, a abertura é interrompida para evitar iniciar arquivos de versões diferentes.

O backup de arquivos não restaura alterações no MySQL. Mudanças futuras no esquema do banco devem manter compatibilidade com a versão anterior ou ter um procedimento próprio de migração e recuperação.

Os logs do servidor ficam em `.runtime/servidor.log`. Para desativar a atualização em um computador, defina `"ativado": false` em `atualizacao.local.json`.

O download usa a [API oficial de arquivos do GitHub](https://docs.github.com/en/rest/repos/contents#download-a-repository-archive-zip), sempre fixando o commit consultado. As permissões de leitura são descritas na mesma documentação.

## Recebimentos no SysLoja

Na pesquisa de pré-vendas do SysLoja, a coluna **Identificação** corresponde ao campo
`orcament.NomeCliente`. O nome SQL não coincide com o rótulo da tela: essa coluna já
exibia `PIZZARIA XEREM`, texto gravado nesse campo pela integração anterior.
O PDV passa a gravar `PIZZARIA` em `NomeCliente` para preencher **Identificação**.
`NomUsu` também recebe `PIZZARIA` e aparece na coluna **Usuário**.

O vínculo do cliente (`CodCli`) e `Origem` não são alterados. Pré-vendas abertas desta
integração com identificação vazia ou `PIZZARIA XEREM` passam para `PIZZARIA` ao receber
um novo envio, após a conferência de turno, produtos e recebimentos. Identificações
personalizadas são preservadas e impedem acúmulos automáticos até conferência.
O programa utiliza a estrutura existente, sem exigir ou criar uma coluna `Identificador`.

O número da pré-venda é gerado pelo `AUTO_INCREMENT` de `sysloja.orcament` e obtido
pela mesma conexão que a criou. O PDV não calcula mais `MAX(NroOrc) + 1`, que podia
reutilizar um número apagado no SysLoja e misturar seu histórico com vendas novas.
Antes de criar novos cabeçalhos, o próximo número precisa superar os números existentes
em cabeçalhos, itens, recebimentos e no histórico local. Um contador abaixo desse limite
interrompe o envio antes das gravações e informa o mínimo seguro para ajuste no SysLoja.
Um mesmo número pode constar no histórico de vários turnos antigos. As conferências
e o status no relatório consideram **número e turno**, confirmando o turno na observação
do SysLoja. Os valores de outros turnos não entram no total da pré-venda atual.

Antes de gravar, o PDV procura envios abertos do turno que já estejam no SysLoja,
mas ainda não tenham vínculo com as vendas locais desse turno. Se houver uma única
correspondência exata de identificação, observação, total, produtos, quantidades,
preços e recebimentos, o sistema apenas recupera o vínculo. O Admin mostra
**envio anterior conferido e vinculado**; produtos e pagamentos não são gravados novamente.
Dados incompletos, divergentes ou duas pré-vendas para o mesmo lote bloqueiam o envio
para conferência. Vendas antigas não são apagadas, desvinculadas nem reenviadas.

### Reparo assistido de envios antigos

O SysLoja desta instalação usa MyISAM nas três tabelas de pré-vendas. Falhas não
desfazem automaticamente suas gravações, embora o banco local use InnoDB. O envio
não repete erros de banco automaticamente e informa os números que exigem conferência.

`reparar_sysloja.py` audita uma venda pendente com pagamento único e as pré-vendas
sem vínculo do mesmo turno. O modo padrão executa apenas consultas e mostra um plano:

```powershell
python .\reparar_sysloja.py --turno NUMERO_DO_TURNO --venda NUMERO_DA_VENDA
```

O plano exige uma única venda local compatível, produtos e preços iguais, ausência
de nota fiscal/venda/atendimento/cliente cadastrado e um único recebimento atual,
identificado pelo último `Id`. Ele lista os números e Ids exatos, o histórico
preservado e uma assinatura de confirmação. Outras pré-vendas incompatíveis bloqueiam
o reparo; não há escolha automática entre pedidos diferentes.

Somente após revisar e autorizar o plano, use `--aplicar --confirmar ASSINATURA`.
Encerre o servidor da pizzaria e o SysLoja antes dessa etapa. A ferramenta bloqueia
as tabelas, repete a conferência e grava um backup completo e sincronizado em disco
em `.backups/reparos_sysloja/` antes de remover qualquer linha. Retira os cabeçalhos
repetidos, seus itens atuais e somente os recebimentos atuais pelos Ids aprovados.
Mantém os recebimentos antigos e não altera as vendas locais. Depois do reparo,
a venda continua pendente para um envio normal com numeração segura.

MyISAM pode manter uma remoção parcial se houver falha. A ferramenta interrompe a
operação e informa o backup. Antes de tentar novamente, audite a restauração com
`--restaurar CAMINHO_DO_BACKUP`; para executá-la, acrescente `--aplicar --confirmar ASSINATURA`.
A restauração só atua antes de a venda local mudar/ser enviada e recusa sobrescrever
alterações externas. O backup contém dados da operação e permanece fora do Git.

Referência: [MySQL: rollback em tabelas não transacionais](https://dev.mysql.com/doc/refman/8.0/en/nontransactional-tables.html)
e [bloqueios explícitos de tabelas](https://dev.mysql.com/doc/refman/8.0/en/lock-tables.html).

No envio ao SysLoja, o PDV utiliza `01 DINHEIRO`, `02 CARTOES`, `03 GETNET` e `04 PIX`,
com os nomes e a situação ativa consultados em `cdfrecto`. Os meios `05 VENDA A PRAZO`
e `06 FUNCIONARIOS` não são oferecidos pelo PDV.

Cada venda tem seus valores conferidos antes do agrupamento. Ao acumular um novo envio,
a pré-venda aberta precisa manter o turno, a identificação, os totais dos produtos e os recebimentos
compatíveis com os registros locais. Os valores por forma são conferidos novamente antes
da confirmação e aparecem discriminados no resultado do envio no Admin.

Se uma pré-venda foi alterada no SysLoja, o envio é interrompido com seu número e a divergência.
Corrija os registros após conferir a operação; o sistema não redistribui automaticamente
valores já enviados. Vendas antigas sem código reconhecido também exigem conferência,
em vez de serem classificadas como dinheiro. A migração reconhece GETNET como código 3;
registros que já receberam um código errado são bloqueados no envio quando o nome identifica outra forma.

## Testes

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Os testes usam bancos e instalações temporárias. Não precisam acessar o MySQL da operação.
