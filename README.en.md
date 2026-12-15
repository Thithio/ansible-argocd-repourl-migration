# ansible-argocd-repourl-migration

[Versão em português](README.md) (full documentation)

Ansible automation that changes the `repoURL` of Argo CD Applications when your git server or Helm repository moves: old GitLab to new GitLab, GitLab to GitHub, Nexus to Harbor.

Changing the URL is the easy part. The hard part is knowing beforehand that the new repository really holds what is running in production. If the folder exists but its content differs, Argo CD will sync the wrong version. This automation compares the files on both sides, switches one Application at a time, and rolls back on its own if the Application does not return to its previous state.

It has been used on real OpenShift clusters, in staging and production, to switch more than 100 Applications. Playbook output, variables and comments are in Portuguese.

| Playbook | What it does | Changes the cluster? |
|---|---|---|
| `levantamento.yml` | Survey: lists Applications on the old origin and checks the new one | No |
| `troca.yml` | Repeats the survey, dry-runs every patch, then switches | Only with `confirmar=APLICAR` |
| `validar.yml` | Counts what is left and checks the switched ones for drift | No |
| `reverter.yml` | Rolls back everything a run switched | Only with `confirmar=REVERTER` |

Survey results: `TROCAR` (ready), `PULADA` (skipped: content differs, could not be compared, or not Synced/Healthy), `BLOQUEADA` (blocked by the AppProject, or owned by an ApplicationSet or a parent Application), `AUSENTE` (repository, revision, path, values file or chart missing).

## Quick start

Requires `ansible-core` 2.15+ and `git`. No `kubectl`, kubeconfig or collections needed by the playbooks themselves.

```bash
cp -r inventories/exemplo-kubernetes inventories/production   # then edit group_vars/argocd.yml

kubectl apply -n argocd -f examples/rbac-serviceaccount.yaml  # least-privilege ServiceAccount
export ARGOCD_K8S_TOKEN="$(kubectl -n argocd create token argocd-repourl --duration=2h)"

I=inventories/production/hosts.ini
ansible-playbook -i $I playbooks/levantamento.yml             # read-only survey
A=$(ls -td "$PWD"/logs/*-levantamento-* | head -1); cat "$A/resumo.md"

ansible-playbook -i $I playbooks/troca.yml -e aprovado="$A" -e modo=dry-run
ansible-playbook -i $I playbooks/troca.yml -e aprovado="$A" -e confirmar=APLICAR -e apps=my-pilot-app
ansible-playbook -i $I playbooks/troca.yml -e aprovado="$A" -e confirmar=APLICAR

T=$(ls -td "$PWD"/logs/*-troca-* | head -1)
ansible-playbook -i $I playbooks/validar.yml  -e registro="$T"
ansible-playbook -i $I playbooks/reverter.yml -e registro="$T" -e confirmar=REVERTER   # undo
```

Repositories that change path as well as host go in `argocd_mapa_repositorios` (old URL: new URL). On OpenShift, set `argocd_autenticacao: openshift` to log in with user and password; the token is revoked at the end.

**Limits:** `http(s)://` URLs only (no SSH, no OCI Helm registries), one Applications namespace per run, and sources that use the repository root are not compared, so they are skipped.

## License

[MIT](LICENSE). Made by [Thiago Angelim](https://github.com/Thithio). Issues and pull requests are welcome.
