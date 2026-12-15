# ansible-argocd-repourl-migration

[![CI](https://github.com/Thithio/ansible-argocd-repourl-migration/actions/workflows/ci.yml/badge.svg)](https://github.com/Thithio/ansible-argocd-repourl-migration/actions/workflows/ci.yml) ![Licença MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-blue)

[English version](README.en.md)

Automação Ansible que troca o `repoURL` das Applications do Argo CD quando o git (ou o repositório Helm) muda de endereço: GitLab antigo para GitLab novo, GitLab para GitHub, Nexus para Harbor.

Trocar a URL é fácil. O difícil é saber, antes, se o repositório novo tem mesmo o que está em produção. Se a pasta existe mas o conteúdo é outro, o Argo CD sincroniza a versão errada. Esta automação compara os arquivos dos dois lados, troca uma Application por vez e desfaz sozinha se algo não voltar ao estado de antes.

Já foi usada em clusters OpenShift reais, em homologação e produção, para trocar mais de 100 Applications.

## Como funciona

```mermaid
flowchart TD
    L["levantamento.yml<br/>só leitura"] --> R["Você revisa o resumo.md"]
    R --> D["troca.yml -e modo=dry-run<br/>testa todos os patches no servidor"]
    D --> T["troca.yml -e confirmar=APLICAR<br/>uma Application por vez"]
    T --> P["patch com trava + hard refresh"]
    P --> Q{"Synced/Healthy<br/>na origem nova?"}
    Q -->|sim| N["próxima"]
    N --> P
    Q -->|não| B["volta esta e para o lote"]
    T --> V["validar.yml<br/>quanto falta e se houve drift"]
    V -.->|se precisar| X["reverter.yml<br/>desfaz a execução inteira"]
```

| Playbook | O que faz | Altera o cluster? |
|---|---|---|
| `levantamento.yml` | Lista as Applications na origem antiga e confere a nova | Não |
| `troca.yml` | Refaz o levantamento, testa e troca | Sim, só com `confirmar=APLICAR` |
| `validar.yml` | Conta o que falta e confere as já trocadas | Não |
| `reverter.yml` | Volta tudo o que uma execução trocou | Sim, só com `confirmar=REVERTER` |

A automação nunca pede um sync. Ela muda o `repoURL`, pede um hard refresh e espera. Application com sync automático continua sincronizando por conta própria, e é por isso que o conteúdo é comparado antes.

### Situações do levantamento

| Situação | Significa |
|---|---|
| `TROCAR` | Repositório, revisão, caminho e arquivos conferem, e a Application está Synced/Healthy |
| `PULADA` | O conteúdo é diferente, não deu para comparar ou a Application não está Synced/Healthy |
| `BLOQUEADA` | O AppProject não aceita a URL nova (`sourceRepos`), ou a Application vem de um ApplicationSet ou de outra Application: a troca é na origem dela |
| `AUSENTE` | Falta o repositório, a branch, o caminho, o arquivo de values, o chart ou a versão |

### Proteções

- **Trava no patch.** O JSON Patch começa com um `test` do valor antigo. Se alguém mexeu na Application depois do levantamento, o servidor recusa.
- **Plano aprovado.** Com `argocd_exigir_aprovacao: true`, a troca só aceita o que está num levantamento revisado e não mudou desde então.
- **Registro antes de alterar.** Se a execução cair no meio, o `reverter.yml` ainda encontra a Application que estava em andamento.
- **Segredos fora da saída.** Token e senha não aparecem nem com `-vvv`. No modo OpenShift, o token é revogado no fim.

## Como usar

Precisa de `ansible-core` 2.15 ou mais novo e de `git`, numa máquina que alcance a API do cluster e os dois repositórios. Não usa `kubectl`, `oc`, kubeconfig nem collections.

**1. Inventário.** Copie o exemplo mais próximo e ajuste (a pasta nova fica fora do git):

```bash
cp -r inventories/exemplo-kubernetes inventories/producao
```

```yaml
argocd_api: https://k8s.example.com:6443
argocd_namespace: argocd
argocd_origem_antiga: https://gitlab.example.com/
argocd_origem_nova: https://github.com/minha-org/
argocd_mapa_repositorios:          # só para quem muda de caminho
  https://gitlab.example.com/plataforma/apps/loja.git: https://github.com/minha-org/loja.git
```

**2. Acesso ao cluster.** Há dois modos, em `argocd_autenticacao`:

- `token`: qualquer Kubernetes, com uma ServiceAccount de permissão mínima.
  ```bash
  kubectl apply -n argocd -f examples/rbac-serviceaccount.yaml
  export ARGOCD_K8S_TOKEN="$(kubectl -n argocd create token argocd-repourl --duration=2h)"
  ```
- `openshift`: usuário e senha, pelo mesmo fluxo do `oc login -u`.

O usuário e a senha do git são perguntados na hora. No GitHub, a senha é um token de acesso. Para repositórios públicos, deixe em branco.

**3. Levantar e revisar** (só leitura):

```bash
I=inventories/producao/hosts.ini
ansible-playbook -i $I playbooks/levantamento.yml
A=$(ls -td "$PWD"/logs/*-levantamento-* | head -1); cat "$A/resumo.md"
```

**4. Testar, sem gravar nada:**

```bash
ansible-playbook -i $I playbooks/troca.yml -e aprovado="$A" -e modo=dry-run
```

**5. Trocar.** Comece por uma Application pouco crítica e depois rode o resto:

```bash
ansible-playbook -i $I playbooks/troca.yml -e aprovado="$A" -e confirmar=APLICAR -e apps=loja
ansible-playbook -i $I playbooks/troca.yml -e aprovado="$A" -e confirmar=APLICAR
```

**6. Validar ou desfazer** a última troca:

```bash
T=$(ls -td "$PWD"/logs/*-troca-* | head -1)
ansible-playbook -i $I playbooks/validar.yml  -e registro="$T"
ansible-playbook -i $I playbooks/reverter.yml -e registro="$T" -e confirmar=REVERTER
```

### Opções

| Opção (`-e`) | Para quê |
|---|---|
| `apps=a,b` | Só estas Applications |
| `modo=dry-run` | Testa no servidor e para |
| `git_usuario_antigo=`, `git_senha_antigo=` | Credencial diferente no repositório antigo |
| `argocd_incluir_divergentes=true` | Troca mesmo com conteúdo diferente ou não comparado. Use com `apps=` e depois de olhar o diff |
| `argocd_incluir_nao_saudaveis=true` | Aceita quem não está Synced/Healthy |
| `detalhar=true` | Mostra os resultados internos, para depurar |

Em CI, use as variáveis de ambiente `ARGOCD_K8S_TOKEN`, `ARGOCD_GIT_USUARIO` e `ARGOCD_GIT_SENHA`. Não passe senha com `-e`: ela aparece na lista de processos.

## Armadilhas que já custaram tempo

- **AppProject esquecido.** Se `sourceRepos` só libera o git antigo, o Argo CD recusa a Application depois da troca. Inclua a URL nova e mantenha a antiga até o fim.
- **Namespace errado parece sucesso.** Listar Applications num namespace que não existe devolve 200 com lista vazia. Aqui, zero Applications é erro.
- **Manifesto no git.** Se a Application também está num arquivo aplicado com `kubectl apply`, troque a URL lá. Senão, o próximo apply desfaz a migração.
- **`HEAD` não é uma branch.** É a branch padrão do repositório, que pode ser outra no destino. O levantamento acusa.
- **Credencial do Argo CD.** O acesso do Argo CD ao repositório novo é configurado nele, não aqui. Cadastre um `repo-creds` antes da primeira troca.
- **Avise as equipes.** Depois da troca, commit no git antigo não chega mais ao cluster.

## Limites

- Só URLs `http(s)://`. Repositórios por SSH e Helm em registro OCI ficam de fora.
- Um namespace de Applications por execução.
- Fonte que usa a raiz do repositório (comum em multi-source com `ref`) não é comparada e fica `PULADA`.
- Arquivos de values no formato `$ref/...` não são conferidos.

## Testes

```bash
python3 -m unittest -v tests/test_automacao.py
```

Rodam os playbooks de verdade contra um Argo CD e um git simulados. O CI também faz o ciclo completo (levantar, trocar, validar e reverter) num Argo CD real, dentro de um cluster kind: [`tests/e2e_kind.py`](tests/e2e_kind.py). O modo `openshift` é testado no CI só com a API simulada.

## Licença

[MIT](LICENSE). Feito por [Thiago Angelim](https://github.com/Thithio). Issues e pull requests são bem-vindos.
