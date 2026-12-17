import json
import re
import os
import html
import subprocess
import time
from typing import Any, Dict

import requests
from fastapi import BackgroundTasks, FastAPI, Request
from rich.console import Console
from rich.panel import Panel

console = Console()
app = FastAPI(title="AIOps Remediator (Zabbix + Graylog + Telegram + Gemini)")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
gmodel = os.getenv("gmodel", "gemini-3.5-flash-lite").strip()

GRAYLOG_URL = os.getenv("GRAYLOG_URL", "http://localhost:9000").rstrip("/")
GRAYLOG_USER = os.getenv("GRAYLOG_USER", "admin")
GRAYLOG_PASSWORD = os.getenv("GRAYLOG_PASSWORD", "admin1234")

COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "60"))
_last_alerts: Dict[str, float] = {}


def run_kubectl(args: list[str]) -> str:
    try:
        res = subprocess.run(
            ["kubectl", *args],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return (res.stdout or res.stderr).strip()
    except Exception as exc:
        return f"Erro kubectl: {exc}"


def query_graylog_logs(target: str, namespace: str) -> str:
    terms = [t.strip() for t in (target, namespace) if t and t.strip()]
    if not terms:
        return "Sem filtro de pod/namespace para consulta no Graylog."
    query = " OR ".join(f'"{t}"' for t in terms)
    try:
        resp = requests.get(
            f"{GRAYLOG_URL}/api/search/universal/relative",
            params={
                "query": query,
                "range": 900,
                "limit": 10,
                "fields": "timestamp,source,message",
            },
            headers={"Accept": "application/json", "X-Requested-By": "aiops-remediator"},
            auth=(GRAYLOG_USER, GRAYLOG_PASSWORD),
            timeout=8,
        )
        if resp.status_code != 200:
            return f"Graylog retornou HTTP {resp.status_code}"
        messages = resp.json().get("messages", [])
        if not messages:
            return "Nenhum log encontrado no Graylog nos últimos 15 min."
        lines = [m.get("message", {}).get("message", "") for m in messages[:5]]
        return "\n".join(filter(None, lines))
    except Exception as exc:
        return f"Falha ao consultar Graylog: {exc}"


def analyze_incident(
    alertname: str,
    namespace: str,
    pod: str,
    summary: str,
    k8s_events: str,
    k8s_logs: str,
    graylog_logs: str,
) -> Dict[str, str]:
    gkey, gmodel = _get_gemini_cfg()
    if gkey:
        prompt = (
            "Analise o incidente de infraestrutura/Kubernetes abaixo e responda de forma direta e objetiva em português.\n"
            f"Alerta: {alertname}\n"
            f"Namespace: {namespace}\n"
            f"Alvo/Pod/Host: {pod}\n"
            f"Resumo: {summary}\n"
            f"Eventos K8s:\n{k8s_events}\n"
            f"Logs K8s:\n{k8s_logs}\n"
            f"Logs Graylog:\n{graylog_logs}\n"
            f"{JSON_SCHEMA_PROMPT}"
        )
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{gmodel}:generateContent",
                params={"key": gkey},
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=20,
            )
            if r.status_code == 200:
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                return {
                    "category": f"Diagnóstico IA ({gmodel})",
                    "diagnosis": text,
                    "action": "Revisar recomendação e aplicar via GitOps (PR + Argo CD).",
                }
            console.print(f"[yellow]Gemini HTTP {r.status_code}: {r.text[:3000]}[/yellow]")
        except Exception as exc:
            console.print(f"[yellow]Falha na chamada Gemini ({exc}), usando fallback local.[/yellow]")

    combined = f"{alertname} {summary} {k8s_events} {k8s_logs} {graylog_logs}".lower()

    if "not found" in k8s_events.lower() or not pod:
        return {
            "category": "Alerta sem pod no K8s / Host",
            "diagnosis": f"Alvo '{pod or 'N/A'}' no namespace '{namespace}': {summary}",
            "action": "Verificar host/trigger no Zabbix ou logs no Graylog.",
        }
    if "imagepullbackoff" in combined or "errimagepull" in combined or "manifest unknown" in combined:
        return {
            "category": "Falha de Imagem (ImagePullBackOff)",
            "diagnosis": "Falha ao baixar a imagem do container (tag inválida ou erro de registry).",
            "action": "Corrigir tag nos manifestos GitOps via Pull Request.",
        }
    if "oomkilled" in combined or "exit code 137" in combined:
        return {
            "category": "Estouro de Memória (OOMKilled)",
            "diagnosis": "Container encerrado por atingir o limite de memória.",
            "action": "Ajustar resources.limits.memory via Pull Request.",
        }
    if "crashloopbackoff" in combined:
        return {
            "category": "CrashLoopBackOff",
            "diagnosis": "Container reiniciando em loop. Verifique variáveis de ambiente e logs no Graylog.",
            "action": "Inspecionar logs no Graylog antes do sync no Argo CD.",
        }

    return {
        "category": f"Anomalia Detectada ({alertname})",
        "diagnosis": f"Resumo: '{summary}'. Eventos e logs coletados.",
        "action": "Análise manual recomendada.",
    }


def _get_telegram_cfg() -> tuple[str, str]:
    tok = os.getenv("TELEGRAM_BOT_TOKEN", "").strip().strip("\"").strip("\x27")
    cid = os.getenv("TELEGRAM_CHAT_ID", "").strip().strip("\"").strip("\x27")
    return tok, cid




AUTO_REMEDIATE = os.getenv("AUTO_REMEDIATE", "true").lower() == "true"

def execute_safe_remediation(action: str, namespace: str, target: str) -> str:
    if not AUTO_REMEDIATE:
        return "Modo dry-run ativo (AUTO_REMEDIATE=false). Nenhuma ação executada."

    if action == "create_namespace" and namespace:
        res = subprocess.run(["kubectl", "create", "namespace", namespace], capture_output=True, text=True)
        if res.returncode == 0:
            return f"✅ Namespace '{namespace}' criado automaticamente."
        return f"⚠️ Falha ao criar namespace '{namespace}': {res.stderr.strip()}"

    if action == "restart_deployment" and namespace and target:
        res = subprocess.run(["kubectl", "rollout", "restart", f"deployment/{target}", "-n", namespace], capture_output=True, text=True)
        if res.returncode == 0:
            return f"✅ Rollout restart aplicado em deployment/{target} ({namespace})."
        return f"⚠️ Falha ao reiniciar deployment/{target}: {res.stderr.strip()}"

    if action == "scale_up" and namespace and target:
        res = subprocess.run(["kubectl", "scale", f"deployment/{target}", "--replicas=2", "-n", namespace], capture_output=True, text=True)
        if res.returncode == 0:
            return f"✅ Deployment '{target}' escalado para 2 réplicas ({namespace})."
        return f"⚠️ Falha ao escalar deployment/{target}: {res.stderr.strip()}"

    return f"ℹ️ Nenhuma ação automática executada (ação: '{action}'). Revisão manual recomendada."


JSON_SCHEMA_PROMPT = """
Responda APENAS com um JSON válido (sem markdown ```json) neste formato:
{
  "diagnosis": "Texto em markdown curto com Causa Raiz e Ações Corretivas Imediatas",
  "remediation_action": "restart_deployment | create_namespace | scale_up | none",
  "target_deployment": "nome-do-deployment-ou-vazio"
}
Regras para remediation_action:
- "create_namespace" se o namespace não existir (NotFound)
- "restart_deployment" em caso de OOMKilled (Exit Code 137) ou CrashLoopBackOff
- "scale_up" se houver sobrecarga ou pico de requisições
- "none" quando exigir revisão manual ou PR/GitOps
"""

def run_ai_and_remediate(raw_ai_text: str, namespace: str, pod: str) -> tuple[str, str]:
    cleaned = raw_ai_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
        diag = str(data.get("diagnosis") or raw_ai_text).strip()
        action = str(data.get("remediation_action") or "none").strip()
        target = str(data.get("target_deployment") or pod or "").strip()
    except Exception:
        diag = raw_ai_text.strip()
        action = "none"
        target = pod or ""

    remediation_status = execute_safe_remediation(action, namespace, target)
    return diag, remediation_status


def _clean_tg_html(text: str) -> str:
    text = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"<i>\1</i>", text)
    text = text.replace("*", "")
    return text

def _md_to_tg_html(text: str) -> str:
    s = html.escape(text.strip())
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"^\*\s+", "• ", s, flags=re.MULTILINE)
    s = re.sub(r"^-\s+", "• ", s, flags=re.MULTILINE)
    return s

def send_telegram(text: str) -> None:
    token, chat_id = _get_telegram_cfg()
    if not token or not chat_id:
        console.print("[yellow]Telegram ainda não configurado (TELEGRAM_BOT_TOKEN/CHAT_ID vazios).[/yellow]")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if r.status_code != 200:
            # Fallback para texto puro caso algum caractere quebre o HTML
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=15,
            )
        if r.status_code == 200:
            console.print("[bold green]✔ Notificação enviada no Telegram.[/bold green]")
        else:
            console.print(f"[red]Erro Telegram ({r.status_code}): {r.text[:3000]}[/red]")
    except Exception as exc:
        console.print(f"[red]Falha ao enviar Telegram: {exc}[/red]")


def process_alert(payload: Dict[str, Any]) -> None:
    alertname = (
        payload.get("alertname")
        or payload.get("trigger_name")
        or payload.get("subject")
        or "AlertaObservabilidade"
    )
    namespace = payload.get("namespace") or "default"
    pod = payload.get("pod") or payload.get("host") or ""
    severity = str(payload.get("severity") or payload.get("nseverity") or "High")
    summary = (
        payload.get("summary")
        or payload.get("message")
        or payload.get("opdata")
        or "Incidente reportado"
    )

    key = f"{alertname}:{namespace}:{pod}"
    now = time.time()
    if now - _last_alerts.get(key, 0) < COOLDOWN_SECONDS:
        console.print(f"[dim]Cooldown ativo para {key}; ignorando duplicata.[/dim]")
        return
    _last_alerts[key] = now

    console.print(
        Panel.fit(
            f"[bold red]Alerta:[/bold red] {alertname} ({severity})\n"
            f"Namespace: [cyan]{namespace}[/cyan] • Alvo: [cyan]{pod or 'N/A'}[/cyan]",
            title="Observability Webhook",
            border_style="red",
        )
    )

    k8s_events = (
        run_kubectl(["get", "events", "-n", namespace, "--field-selector", f"involvedObject.name={pod}"])
        if pod
        else ""
    )
    k8s_logs = run_kubectl(["logs", pod, "-n", namespace, "--tail=30"]) if pod else ""
    graylog_logs = query_graylog_logs(pod, namespace)

    result = analyze_incident(alertname, namespace, pod, summary, k8s_events, k8s_logs, graylog_logs)
    diag_text, remediation_status = run_ai_and_remediate(result["diagnosis"], namespace, pod)
    result["diagnosis"] = diag_text

    msg = (
        "⚠️ AIOps K8s (Zabbix + Graylog + Grafana)\n\n"
        f"Alerta: {alertname} ({severity})\n"
        f"Alvo: {namespace}/{pod or 'cluster'}\n"
        f"Classificação: {result['category']}\n"
        f"Diagnóstico: {result['diagnosis']}\n"
        f"Ação: {result['action']}"
    )
    sev_icon = "🔴" if severity.lower() in ("critical", "high", "disaster") else "🟡"
    safe_diag = html.escape(result["diagnosis"].replace("**", ""))
    safe_action = html.escape(result["action"])

    sev_icon = "🔴" if severity.lower() in ("critical", "high", "disaster") else "🟡"
    diag_html = _md_to_tg_html(result["diagnosis"][:3000])
    msg = (
        f"{sev_icon} <b>AIOps K8s • Zabbix + Graylog + Gemini</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Alerta:</b> <code>{html.escape(alertname)}</code> ({html.escape(severity)})\n"
        f"<b>Alvo:</b> <code>{html.escape(namespace)}/{html.escape(pod)}</code>\n"
        f"<b>Motor:</b> {html.escape(result['category'])}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{diag_html}\n\n"
        f"<b>Ação:</b> <i>{html.escape(result['action'])}</i>"
    )

    console.print(
        Panel(
            f"[bold cyan]{result['category']}[/bold cyan]\n\n{result['diagnosis']}\n\n[bold green]Ação:[/bold green] {result['action']}",
            title="[bold magenta]🤖 Análise Gemini[/bold magenta]",
            border_style="cyan",
            padding=(1, 2),
        )
    )
    _rem = remediation_status if "remediation_status" in locals() else "Nenhuma ação automática executada."
    if "<b>Auto-Remediação:</b>" not in msg:
        msg = msg + f"\n\n<b>Auto-Remediação:</b>\n<code>{html.escape(_rem)}</code>"
    msg = _clean_tg_html(msg) if "_clean_tg_html" in globals() else msg
    send_telegram(msg)


def _get_gemini_cfg() -> tuple[str, str]:
    key = os.getenv("GEMINI_API_KEY", "").strip().strip("\"").strip("\x27")
    model = os.getenv("gmodel", "gemini-3.5-flash-lite").strip().strip("\"").strip("\x27") or "gemini-3.5-flash-lite"
    return key, model


@app.get("/health")
def health():
    tok, cid = _get_telegram_cfg()
    gkey, _ = _get_gemini_cfg()
    return {
        "status": "ok",
        "gemini_enabled": bool(gkey),
        "telegram_enabled": bool(tok and cid),
        "cooldown_seconds": int(os.getenv("COOLDOWN_SECONDS", str(COOLDOWN_SECONDS))),
    }


@app.post("/webhook/alert")
async def alert_webhook(request: Request, background_tasks: BackgroundTasks):
    try:
        data = await request.json()
        if not isinstance(data, dict):
            data = {"raw": data}
    except Exception:
        raw_body = (await request.body()).decode("utf-8", errors="replace")
        data = {"message": raw_body}
    background_tasks.add_task(process_alert, data)
    return {"status": "accepted"}
