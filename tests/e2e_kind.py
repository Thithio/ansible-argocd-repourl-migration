"""Ponta a ponta num Argo CD de verdade, dentro de um cluster kind (é o que o CI roda).

Pré-requisitos: kubectl apontando para um kind DESCARTÁVEL com o Argo CD instalado no namespace argocd.
Uso, na raiz do repositório:  python3 tests/e2e_kind.py
"""
import base64
import ipaddress
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import simulador as sim  # noqa: E402

RAIZ = pathlib.Path(__file__).resolve().parent.parent
CM = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {nome}\ndata:\n  valor: '{valor}'\n"


def sh(*cmd, **kw):
    return subprocess.run([str(c) for c in cmd], check=True, text=True, stdout=subprocess.PIPE, **kw).stdout


def app(nome):
    return json.loads(sh("kubectl", "-n", sim.NS, "get", "applications.argoproj.io", nome, "-o", "json"))


def estado(nome):
    st = app(nome).get("status", {})
    return f"{st.get('sync', {}).get('status')}/{st.get('health', {}).get('status')}"


def esperar_saudaveis(nomes, limite=300):
    fim = time.time() + limite
    while time.time() < fim:
        atual = {n: estado(n) for n in nomes}
        if set(atual.values()) == {"Synced/Healthy"}:
            return
        time.sleep(3)
    print(json.dumps({n: app(n).get("status") for n in nomes}, indent=1))
    raise SystemExit(f"Applications não ficaram Synced/Healthy: {atual}")


def main():
    contexto = sh("kubectl", "config", "current-context").strip()
    if not contexto.startswith("kind-"):
        raise SystemExit(f"Contexto {contexto} não é um kind: este teste só roda num cluster descartável.")

    # Endereço do host na rede do kind: serve tanto para os pods quanto para o ansible-playbook.
    redes = json.loads(sh("docker", "network", "inspect", "kind"))[0]["IPAM"]["Config"]
    host = next(r["Gateway"] for r in redes if r.get("Gateway") and ipaddress.ip_address(r["Gateway"]).version == 4)

    tmp = pathlib.Path(tempfile.mkdtemp()).resolve()
    charts = {"loja/cm.yaml": CM.format(nome="loja", valor=1)}
    sim.criar_repo(tmp / "antigo/time/charts.git", {**charts, "difere/cm.yaml": CM.format(nome="difere", valor=1)})
    sim.criar_repo(tmp / "novo/time/charts.git", {**charts, "difere/cm.yaml": CM.format(nome="difere", valor=2)})
    for repo in ("antigo/time/sub/site.git", "novo/org/site.git"):
        sim.criar_repo(tmp / repo, {"k8s/cm.yaml": CM.format(nome="site", valor=1)})
    _, antiga = sim.servidor_git(tmp / "antigo", anonimo=True, escuta="0.0.0.0", endereco=host)
    _, nova = sim.servidor_git(tmp / "novo", anonimo=True, escuta="0.0.0.0", endereco=host)

    urls = {"loja": antiga + "time/charts.git", "difere": antiga + "time/charts.git", "site": antiga + "time/sub/site.git"}
    caminhos = {"loja": "loja", "difere": "difere", "site": "k8s"}
    for nome, url in urls.items():
        manifesto = {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application", "metadata": {"name": nome, "namespace": sim.NS},
                     "spec": {"project": "default", "source": {"repoURL": url, "path": caminhos[nome], "targetRevision": "HEAD"},
                              "destination": {"server": "https://kubernetes.default.svc", "namespace": "default"},
                              "syncPolicy": {"automated": {}}}}
        sh("kubectl", "apply", "-f", "-", input=json.dumps(manifesto))
    esperar_saudaveis(urls)

    sh("kubectl", "apply", "-n", sim.NS, "-f", RAIZ / "examples/rbac-serviceaccount.yaml")
    token = sh("kubectl", "-n", sim.NS, "create", "token", "argocd-repourl", "--duration=1h").strip()
    cluster = json.loads(sh("kubectl", "config", "view", "--raw", "--minify", "-o", "json"))["clusters"][0]["cluster"]
    (tmp / "ca.pem").write_bytes(base64.b64decode(cluster["certificate-authority-data"]))

    (tmp / "inv/group_vars").mkdir(parents=True)
    (tmp / "inv/hosts.ini").write_text((RAIZ / "inventories/exemplo-kubernetes/hosts.ini").read_text())
    (tmp / "inv/group_vars/argocd.yml").write_text(json.dumps({
        "argocd_ambiente": "kind", "argocd_autenticacao": "token", "argocd_api": cluster["server"],
        "argocd_ca_path": str(tmp / "ca.pem"), "argocd_namespace": sim.NS, "argocd_origem_antiga": antiga,
        "argocd_origem_nova": nova, "argocd_mapa_repositorios": {urls["site"]: nova + "org/site.git"},
        "argocd_exigir_aprovacao": True}))

    def rodar(playbook, **extra):
        cmd = ["ansible-playbook", "-i", tmp / "inv/hosts.ini", RAIZ / f"playbooks/{playbook}.yml",
               "-e", json.dumps({"usuario": "", "senha": "", "argocd_registro_base": str(tmp / "logs/kind"), **extra})]
        r = subprocess.run([str(c) for c in cmd], cwd=RAIZ, env={**os.environ, "ARGOCD_K8S_TOKEN": token}, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        print(r.stdout, flush=True)
        assert r.returncode == 0, f"{playbook} falhou"
        assert token not in r.stdout, "o token apareceu na saída"
        return r.stdout

    def pasta(tipo):
        return str(sorted((tmp / "logs").glob(f"kind-{tipo}-*"))[-1])

    def url_atual(nome):
        return app(nome)["spec"]["source"]["repoURL"]

    rodar("levantamento")
    plano = {p["app"]: p["situacao"] for p in json.loads(pathlib.Path(pasta("levantamento"), "plano.json").read_text())}
    assert plano == {"loja": "TROCAR", "site": "TROCAR", "difere": "PULADA"}, plano

    assert "Trocadas e verificadas: 2 de 2" in rodar("troca", aprovado=pasta("levantamento"), confirmar="APLICAR")
    assert url_atual("loja") == nova + "time/charts.git" and url_atual("site") == nova + "org/site.git"
    assert url_atual("difere") == urls["difere"]
    assert "com drift: 0" in rodar("validar", registro=pasta("troca"))

    rodar("reverter", registro=pasta("troca"), confirmar="REVERTER")
    assert {n: url_atual(n) for n in urls} == urls
    print("E2E ok: levantamento, troca, validação e volta num Argo CD real.")


if __name__ == "__main__":
    main()
