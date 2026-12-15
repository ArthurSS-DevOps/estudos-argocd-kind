# Kubernetes GitOps Lab + Copiloto SRE (AIOps)

Laboratório completo de infraestrutura cloud-native rodando localmente em **Kind (Kubernetes in Docker)** com provisionamento automatizado via **GitHub Actions (Self-Hosted Runner)**, entrega contínua com **Argo CD**, observabilidade com **Prometheus/Grafana** e um **Copiloto SRE em Python** (somente leitura) com LLM Tool Calling.

## Arquitetura

    GitHub (main)
     ├── GitHub Actions (Self-Hosted Runner - Ubuntu)
     │    └── scripts/bootstrap.sh ──► Cluster Kind (3 nós)
     │                                   ├── Ingress-NGINX (argo.local / grafana.local)
     │                                   ├── Argo CD (Auto-Sync / Prune / Self-Heal ──► app/)
     │                                   └── kube-prometheus-stack (Prometheus + Alertmanager + Grafana)
     └── copilot/k8s_copilot.py (CLI Read-Only)
          └── LLM Tool Calling ──► kubectl + Argo CD CRDs + PromQL (API Proxy)

## Stack Utilizada

* **Orquestração & Containers:** Kubernetes (Kind - 1 control-plane + 2 workers), Docker, Helm
* **CI/CD & GitOps:** GitHub Actions (Self-Hosted Runner), Argo CD, NGINX Ingress Controller
* **Observabilidade:** Prometheus (PromQL), Alertmanager, Grafana (`kube-prometheus-stack`)
* **AIOps / Automação:** Python, OpenAI SDK (compatível com Gemini API e Ollama), Rich CLI

## Como funciona o provisionamento (CI/CD)

O workflow `.github/workflows/bootstrap-cluster.yaml` executa o script idempotente `scripts/bootstrap.sh` no runner local:

* **Disparo manual (`workflow_dispatch`):** permite subir o cluster ou recriá-lo do zero (`recreate_cluster: true`).
* **Disparo automático (`push`):** reexecuta apenas quando há mudanças em `kind-3nodes.yaml`, `infra/`, `argocd/` ou `scripts/bootstrap.sh`.
* **Entrega contínua (`app/`):** gerenciada automaticamente pelo Argo CD (`web-estudos`).

## Como rodar o K8s GitOps Copilot (Read-Only)

    python3 -m venv copilot/.venv
    source copilot/.venv/bin/activate
    pip install -r copilot/requirements.txt

    cp copilot/.env.example copilot/.env
    # Edite copilot/.env com sua chave de API (ou aponte para http://localhost:11434/v1 para usar Ollama local)

    set -a && source copilot/.env && set +a
    python copilot/k8s_copilot.py

### Ferramentas disponíveis para o agente (somente leitura)

* `get_cluster_resources`: consulta `nodes`, `pods`, `deployments`, `services`, `ingresses`, `events` e `namespaces`.
* `describe_pod` e `get_pod_logs`: investiga detalhes, eventos e logs recentes de pods.
* `get_argocd_status`: verifica saúde, sincronização, revisão Git e histórico das Applications.
* `query_prometheus`: executa queries PromQL diretamente via API Proxy do Kubernetes.
