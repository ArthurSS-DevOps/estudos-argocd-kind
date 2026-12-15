#!/usr/bin/env bash
set -euo pipefail

CLUSTER_NAME="estudos-gitops"
RECREATE="${1:-false}"

if [ "$RECREATE" = "true" ] && kind get clusters | grep -qx "$CLUSTER_NAME"; then
  echo "Recriando cluster $CLUSTER_NAME..."
  kind delete cluster --name "$CLUSTER_NAME"
fi

if ! kind get clusters | grep -qx "$CLUSTER_NAME"; then
  echo "Criando cluster $CLUSTER_NAME com kind-3nodes.yaml..."
  kind create cluster --name "$CLUSTER_NAME" --config kind-3nodes.yaml
else
  echo "Cluster $CLUSTER_NAME já existe. Reutilizando..."
fi

kubectl config use-context "kind-${CLUSTER_NAME}"
kubectl cluster-info

# 1. Ingress-NGINX para Kind
kubectl apply -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/main/deploy/static/provider/kind/deploy.yaml
kubectl wait --namespace ingress-nginx \
  --for=condition=ready pod \
  --selector=app.kubernetes.io/component=controller \
  --timeout=180s

# 2. Argo CD (em modo HTTP para funcionar atrás do Ingress local)
kubectl create namespace argocd --dry-run=client -o yaml | kubectl apply -f -
kubectl apply --server-side --force-conflicts -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml
kubectl patch configmap argocd-cmd-params-cm -n argocd \
  --type merge -p '{"data":{"server.insecure":"true"}}'
kubectl rollout restart deployment argocd-server -n argocd
kubectl rollout status deployment argocd-server -n argocd --timeout=240s

# 3. Monitoramento (Prometheus + Grafana + Alertmanager) via Helm
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install monitor prometheus-community/kube-prometheus-stack \
  --namespace monitoring --create-namespace --wait --timeout 10m

# 4. Aplica os manifestos versionados em infra/ e argocd/
if [ -d "infra" ] && find infra -type f \( -name "*.yaml" -o -name "*.yml" \) | grep -q .; then
  kubectl apply -R -f infra/
fi

if [ -d "argocd" ] && find argocd -type f \( -name "*.yaml" -o -name "*.yml" \) | grep -q .; then
  kubectl apply -R -f argocd/
fi
