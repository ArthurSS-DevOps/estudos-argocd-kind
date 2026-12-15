import json
import os
import subprocess
import urllib.parse
from openai import OpenAI
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text

console = Console()

ALLOWED_RESOURCES = {
    "nodes", "pods", "deployments", "services", "ingresses", "events", "namespaces"
}
_PROM_SVC_CACHE = None

SYSTEM_PROMPT = """
Você é um Copiloto SRE/DevOps especialista em Kubernetes (Kind), Prometheus (PromQL) e Argo CD.
Você opera em modo SOMENTE-LEITURA no cluster 'estudos-gitops'.
Regras:
- Nunca invente métricas, nomes de pods ou status: sempre use as ferramentas disponíveis para checar o estado ao vivo.
- Para perguntas complexas, encadeie várias ferramentas antes de responder.
- Em PromQL, prefira queries diretas e objetivas (ex: node_memory_MemAvailable_bytes).
- Responda em português, de forma clara, técnica e visualmente organizada (use listas ou tabelas Markdown quando comparar nós, pods ou métricas).
"""


def run_kubectl(args: list[str], max_chars: int | None = 6000) -> str:
    try:
        res = subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=20)
        output = res.stdout if res.returncode == 0 else f"ERRO: {res.stderr.strip()}"
        return output[:max_chars] if max_chars is not None else output
    except Exception as e:
        return f"ERRO ao executar kubectl: {e}"


def get_cluster_resources(resource: str, namespace: str = "all") -> str:
    resource = resource.lower().strip()
    if resource not in ALLOWED_RESOURCES:
        return f"Recurso '{resource}' não permitido. Permitidos: {sorted(ALLOWED_RESOURCES)}"
    args = ["get", resource, "-o", "wide"]
    if resource not in {"nodes", "namespaces"}:
        args += ["-A"] if namespace == "all" else ["-n", namespace]
    return run_kubectl(args)


def describe_pod(pod_name: str, namespace: str = "default") -> str:
    return run_kubectl(["describe", "pod", pod_name, "-n", namespace])


def get_pod_logs(pod_name: str, namespace: str = "default", tail_lines: int = 50) -> str:
    tail = str(min(max(int(tail_lines), 1), 200))
    return run_kubectl(["logs", pod_name, "-n", namespace, f"--tail={tail}"])


def _find_prometheus_service() -> str:
    global _PROM_SVC_CACHE
    if _PROM_SVC_CACHE:
        return _PROM_SVC_CACHE
    raw = run_kubectl(["get", "svc", "-n", "monitoring", "-o", "json"], max_chars=None)
    data = json.loads(raw)
    for item in data.get("items", []):
        name = item["metadata"]["name"]
        cluster_ip = item.get("spec", {}).get("clusterIP", "")
        ports = [p.get("port") for p in item.get("spec", {}).get("ports", [])]
        if cluster_ip != "None" and 9090 in ports and "prometheus" in name:
            _PROM_SVC_CACHE = name
            return name
    raise RuntimeError("Service do Prometheus na porta 9090 não encontrado no namespace monitoring.")


def query_prometheus(promql: str) -> str:
    try:
        svc = _find_prometheus_service()
        encoded = urllib.parse.quote(promql, safe="")
        path = f"/api/v1/namespaces/monitoring/services/http:{svc}:9090/proxy/api/v1/query?query={encoded}"
        return run_kubectl(["get", "--raw", path])
    except Exception as e:
        return f"ERRO na consulta Prometheus: {e}"


def get_argocd_status(app_name: str = "") -> str:
    args = ["get", "applications.argoproj.io", "-n", "argocd", "-o", "json"]
    if app_name:
        args = ["get", "applications.argoproj.io", app_name, "-n", "argocd", "-o", "json"]
    raw = run_kubectl(args, max_chars=None)
    if raw.startswith("ERRO"):
        return raw
    data = json.loads(raw)
    items = data["items"] if "items" in data else [data]
    summary = []
    for app in items:
        status = app.get("status", {})
        op = status.get("operationState", {})
        summary.append({
            "name": app["metadata"]["name"],
            "repo": app["spec"]["source"].get("repoURL"),
            "path": app["spec"]["source"].get("path"),
            "health": status.get("health", {}).get("status"),
            "sync_status": status.get("sync", {}).get("status"),
            "revision": status.get("sync", {}).get("revision"),
            "last_operation": {
                "phase": op.get("phase"),
                "message": op.get("message"),
                "finishedAt": op.get("finishedAt"),
            },
            "recent_history": status.get("history", [])[-3:],
        })
    return json.dumps(summary, indent=2, ensure_ascii=False)[:6000]


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_cluster_resources",
            "description": "Lista recursos do cluster (nodes, pods, deployments, services, ingresses, events, namespaces).",
            "parameters": {
                "type": "object",
                "properties": {
                    "resource": {"type": "string", "enum": sorted(ALLOWED_RESOURCES)},
                    "namespace": {"type": "string", "description": "Nome do namespace ou 'all' para todos.", "default": "all"},
                },
                "required": ["resource"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_pod",
            "description": "Retorna detalhes e eventos recentes de um pod específico.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pod_name": {"type": "string"},
                    "namespace": {"type": "string", "default": "default"},
                },
                "required": ["pod_name", "namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pod_logs",
            "description": "Lê as últimas linhas de log de um pod.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pod_name": {"type": "string"},
                    "namespace": {"type": "string", "default": "default"},
                    "tail_lines": {"type": "integer", "default": 50},
                },
                "required": ["pod_name", "namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_prometheus",
            "description": "Executa uma consulta instantânea PromQL no Prometheus do cluster.",
            "parameters": {
                "type": "object",
                "properties": {
                    "promql": {"type": "string", "description": "Expressão PromQL válida."},
                },
                "required": ["promql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_argocd_status",
            "description": "Consulta status de saúde, sincronização, revisão Git e histórico de deploys no Argo CD.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {"type": "string", "description": "Nome da Application (vazio lista todas).", "default": ""},
                },
            },
        },
    },
]

TOOL_MAP = {
    "get_cluster_resources": get_cluster_resources,
    "describe_pod": describe_pod,
    "get_pod_logs": get_pod_logs,
    "query_prometheus": query_prometheus,
    "get_argocd_status": get_argocd_status,
}


def render_banner(model: str):
    header = Text()
    header.append("K8s GitOps Copilot", style="bold cyan")
    header.append("  •  ", style="dim")
    header.append("Cluster: ", style="dim")
    header.append("estudos-gitops (Kind)", style="bold white")
    header.append("  •  ", style="dim")
    header.append("Modo: ", style="dim")
    header.append("Read-Only", style="bold green")
    header.append("\n")
    header.append("LLM: ", style="dim")
    header.append(model, style="magenta")
    header.append("  •  ", style="dim")
    header.append("Stack: ", style="dim")
    header.append("Kubernetes + Argo CD + Prometheus", style="white")

    console.print(Panel(header, border_style="cyan", padding=(0, 2)))
    console.print("[dim]Digite sua pergunta ou 'sair' para encerrar.[/dim]\n")


def main():
    base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
    api_key = os.getenv("LLM_API_KEY", "ollama")
    model = os.getenv("LLM_MODEL", "qwen2.5:7b")

    client = OpenAI(base_url=base_url, api_key=api_key)
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    render_banner(model)

    while True:
        try:
            user_input = console.input("[bold cyan]❯ Você:[/bold cyan] ").strip()
        except (KeyboardInterrupt, EOFError):
            console.print("\n[dim]Encerrando Copiloto...[/dim]")
            break
        if not user_input or user_input.lower() in {"sair", "exit", "quit"}:
            console.print("[dim]Encerrando Copiloto...[/dim]")
            break

        messages.append({"role": "user", "content": user_input})

        with console.status("[bold yellow]Analisando cluster...[/bold yellow]", spinner="dots"):
            for _ in range(6):
                try:
                    response = client.chat.completions.create(
                        model=model,
                        messages=messages,
                        tools=TOOLS,
                        tool_choice="auto",
                    )
                except Exception as e:
                    console.print(Panel(f"[bold red]{e}[/bold red]", title="Erro na API", border_style="red"))
                    messages.pop()
                    break

                msg = response.choices[0].message
                messages.append(msg.model_dump(exclude_none=True))

                if not msg.tool_calls:
                    console.print()
                    console.print(
                        Panel(
                            Markdown(msg.content or ""),
                            title="[bold green]✦ K8s Copilot[/bold green]",
                            title_align="left",
                            border_style="green",
                            padding=(1, 2),
                        )
                    )
                    console.print()
                    break

                for call in msg.tool_calls:
                    fn_name = call.function.name
                    fn_args = json.loads(call.function.arguments or "{}")
                    args_fmt = ", ".join(f"{k}={v!r}" for k, v in fn_args.items())
                    console.print(f"  [dim]⚙[/dim] [yellow]{fn_name}[/yellow][dim]({args_fmt})[/dim]")
                    try:
                        result = TOOL_MAP[fn_name](**fn_args) if fn_name in TOOL_MAP else "Ferramenta desconhecida."
                    except Exception as e:
                        result = f"ERRO ao executar {fn_name}: {e}"
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": str(result),
                    })


if __name__ == "__main__":
    main()
