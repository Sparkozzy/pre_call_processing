import asyncio
import httpx
import os
import random
import uuid
import csv
import io
from datetime import datetime, timezone, timedelta
import zoneinfo
from database import get_supabase_async

# Configuração de Fusos Horários
UTC = timezone.utc
BR_TIMEZONE = zoneinfo.ZoneInfo("America/Sao_Paulo")

def get_utc_now():
    """Retorna o horário atual em UTC para persistência em banco de dados."""
    return datetime.now(UTC).isoformat()


def fix_mojibake(text: str) -> str:
    """Decodifica iterativamente trechos UTF-8 corrompidos por dupla codificação Latin-1, mesmo em strings mistas."""
    if not isinstance(text, str) or not text:
        return text
    import re

    def _clean_chunk(chunk: str) -> str:
        cur = chunk
        for _ in range(10):
            decoded = None
            for enc in ("cp1252", "latin-1"):
                try:
                    candidate = cur.encode(enc).decode("utf-8")
                    if candidate != cur:
                        decoded = candidate
                        break
                except (UnicodeEncodeError, UnicodeDecodeError):
                    continue
            if decoded is None:
                break
            cur = decoded
        return cur

    # Primeiro tenta na string inteira; se falhar por mistura de UTF-8 limpo, limpa trecho a trecho
    whole = _clean_chunk(text)
    if whole != text:
        return whole
    return re.sub(r"[^\x00-\x7f]+(?:\s+[^\x00-\x7f]+)*", lambda m: _clean_chunk(m.group(0)), text)

def get_br_now():
    """Retorna o horário atual em fuso Brasília para lógica interna."""
    return datetime.now(BR_TIMEZONE)

def parse_iso_to_br(iso_date: str) -> datetime:
    """Converte uma string ISO 8601 para datetime no fuso de Brasília."""
    try:
        dt = datetime.fromisoformat(iso_date.replace('Z', '+00:00'))
        return dt.astimezone(BR_TIMEZONE)
    except Exception as e:
        raise ValueError(f"Formato de data inválido: {iso_date}. Esperado ISO 8601.")

def adjust_to_business_hours(dt: datetime, horario_inicio: str, horario_fim: str) -> datetime:
    """
    Garante que a data/hora dt (que deve estar no timezone de Brasília) esteja
    dentro do intervalo de horário de funcionamento configurado e em dias úteis (Segunda a Sexta).
    Se estiver fora, move para o próximo horário/dia útil disponível.
    """
    h_ini_hour, h_ini_min = map(int, horario_inicio.split(":"))
    h_fim_hour, h_fim_min = map(int, horario_fim.split(":"))
    
    # 1. Se cair em final de semana, move imediatamente para a próxima Segunda-feira
    # weekday(): 0 = Segunda ... 4 = Sexta, 5 = Sábado, 6 = Domingo
    if dt.weekday() == 5:  # Sábado -> soma 2 dias para ir pra Segunda
        dt = dt + timedelta(days=2)
        return dt.replace(hour=h_ini_hour, minute=h_ini_min, second=0, microsecond=0)
    elif dt.weekday() == 6:  # Domingo -> soma 1 dia para ir pra Segunda
        dt = dt + timedelta(days=1)
        return dt.replace(hour=h_ini_hour, minute=h_ini_min, second=0, microsecond=0)
    
    # Cria os datetimes de limite para o dia atual de dt
    dt_start = dt.replace(hour=h_ini_hour, minute=h_ini_min, second=0, microsecond=0)
    dt_end = dt.replace(hour=h_fim_hour, minute=h_fim_min, second=0, microsecond=0)
    
    if dt >= dt_end:
        # Se passou do limite do dia atual, joga para o início do dia seguinte
        next_day = dt + timedelta(days=1)
        # Se o dia seguinte for Sábado ou Domingo, avança para Segunda-feira
        if next_day.weekday() == 5:  # Sábado -> pula 2 dias (Segunda)
            next_day = next_day + timedelta(days=2)
        elif next_day.weekday() == 6:  # Domingo -> pula 1 dia (Segunda)
            next_day = next_day + timedelta(days=1)
            
        return next_day.replace(hour=h_ini_hour, minute=h_ini_min, second=0, microsecond=0)
    elif dt < dt_start:
        # Se está antes do limite do dia atual, joga para o início do dia atual
        return dt_start
    return dt

def strip_markdown(text: str) -> str:
    """Remove caracteres especiais de Markdown para compatibilidade com TTS/Retell."""
    import re
    # Bold/Italic
    text = re.sub(r'\*\*(.*?)\*\*', r'\1', text)
    text = re.sub(r'__(.*?)__', r'\1', text)
    text = re.sub(r'\*(.*?)\*', r'\1', text)
    # Headers
    text = re.sub(r'#+\s*(.*)', r'\1', text)
    # Bullets
    text = re.sub(r'^[\s\t]*[-\*\+]\s+', '', text, flags=re.MULTILINE)
    # Blockquotes
    text = re.sub(r'^>\s+', '', text, flags=re.MULTILINE)
    return text.strip()

async def run_step_with_retry(execution_id: str, workflow_name: str, oqf: str, step_input: dict, max_retries: int, worker_func=None) -> dict:
    """
    Executa a lógica de uma etapa específica de forma assíncrona com exponential backoff.
    Step Name: {workflow_name}_{oqf}
    """
    step_full_name = f"{workflow_name}_{oqf}"
    supabase_async = await get_supabase_async()
    attempt = 1
    
    while attempt <= max_retries:
        started_at = get_utc_now()
        br_started_at = get_br_now().isoformat()
        
        try:
            if worker_func:
                logic_output = await worker_func(step_input)
                output = {
                    "status": "ok",
                    "version": "v3-async-arq",
                    "data": logic_output,
                    "processed_at_utc": started_at,
                    "internal_br_log": br_started_at
                }
            else:
                await asyncio.sleep(0.5)
                output = {
                    "status": "ok",
                    "version": "v3-async-arq",
                    "step": step_full_name, 
                    "processed_at_utc": started_at,
                    "internal_br_log": br_started_at
                }
            
            # Registro de Detalhe (Sucesso) via client async
            await supabase_async.table('workflow_step_executions').insert({
                'execution_id': execution_id,
                'step_name': step_full_name,
                'status': 'SUCCESS',
                'attempt': attempt,
                'input_data': step_input,
                'output_data': output,
                'started_at': started_at,
                'completed_at': get_utc_now()
            }).execute()
            
            return output
            
        except Exception as error:
            # Registro de Detalhe (Falha imutável) via client async
            await supabase_async.table('workflow_step_executions').insert({
                'execution_id': execution_id,
                'step_name': step_full_name,
                'status': 'FAILED',
                'attempt': attempt,
                'input_data': step_input,
                'error_details': str(error),
                'started_at': started_at,
                'completed_at': get_utc_now()
            }).execute()
            
            if attempt == max_retries: 
                raise Exception(f"Etapa {step_full_name} falhou após {max_retries} tentativas: {str(error)}")
            
            # Exponential Backoff com Jitter para evitar thundering herd
            delay = min(2 ** attempt + random.uniform(0, 1), 30)
            await asyncio.sleep(delay)
            attempt += 1

async def schedule_execution_node(ctx, execution_id: str, payload: dict):
    """
    Nó de Agendamento Assíncrono (Redis/ARQ):
    - Se a data for passada ou ausente, continua imediatamente.
    - Se for futura, usa o Redis (ARQ _defer_until) para agendar de forma persistente.
    """
    workflow_name = payload.get('workflow_name', 'envia_ligacao')
    quando_ligar_raw = payload.get('quando_ligar')
    
    supabase_async = await get_supabase_async()
    
    # Garante que o registro mestre de execução existe no Supabase (necessário para agendamento em lote do CSV)
    try:
        check_res = await supabase_async.table('workflow_executions').select('id').eq('id', execution_id).execute()
        if not check_res.data:
            master_data = {
                'id': execution_id,
                'workflow_name': workflow_name,
                'trigger_event_id': payload.get('from_batch_id') or execution_id,
                'status': 'PENDING',
                'input_data': payload,
                'started_at': get_utc_now()
            }
            await supabase_async.table('workflow_executions').insert(master_data).execute()
            print(f"ℹ️ Criou registro mestre de execução no Supabase para o lead {execution_id}")
    except Exception as e:
        print(f"⚠️ Erro ao verificar/criar registro mestre de execução: {e}")

    if not quando_ligar_raw:
        # Execução imediata
        await continue_workflow_execution(ctx, execution_id, payload)
        return

    # 1. Comparação de datas e Trava 2 de Horário Comercial (a partir das 08:00 até 20:00)
    data_agendada = parse_iso_to_br(quando_ligar_raw)
    agora = get_br_now()
    
    start_hour = 8
    end_hour = 20
    if data_agendada.hour < start_hour or data_agendada.hour >= end_hour or data_agendada.weekday() >= 5:
        data_agendada = data_agendada.replace(hour=start_hour, minute=0, second=0, microsecond=0)
        if data_agendada <= agora:
            data_agendada += timedelta(days=1)
        while data_agendada.weekday() >= 5:
            data_agendada += timedelta(days=1)
        print(f"🛑 [TRAVA 2] Data ajustada para horário comercial: {data_agendada.isoformat()} BRT")
    
    step_input = {"quando_ligar_original": quando_ligar_raw, "agora_br": agora.isoformat()}
    
    if data_agendada <= agora:
        # Execução Imediata
        output = {"decisao": "EXECUCAO_IMEDIATA", "motivo": "Data no passado ou agora"}
        await run_step_with_retry(execution_id, workflow_name, 'agendamento_redis', step_input, 1)
        await continue_workflow_execution(ctx, execution_id, payload)
    else:
        # Agendamento persistente via Redis/ARQ
        output = {"decisao": "AGENDADO_REDIS", "agendado_para": data_agendada.isoformat()}
        
        # Enfileira o job com atraso (deferred) para o Redis processar com segurança
        await ctx['redis'].enqueue_job(
            'continue_workflow_execution',
            execution_id,
            payload,
            _defer_until=data_agendada + timedelta(seconds=random.randint(0, 15))
        )
        
        # Garante a rastreabilidade (Nó concluído)
        await run_step_with_retry(execution_id, workflow_name, 'agendamento_redis', {**step_input, **output}, 1)

async def continue_workflow_execution(ctx, execution_id: str, payload: dict):
    """
    Continuação do Workflow (executada de forma assíncrona pelo Worker ARQ):
    Realizado agora ou deferido via Redis.
    """
    workflow_name = payload.get('workflow_name', 'envia_ligacao')
    supabase_async = await get_supabase_async()
    
    # 0. Checagem do Kill Switch (Cancelamento)
    batch_id = payload.get("from_batch_id")
    is_cancelled = False
    
    try:
        # Checa flag global no Redis
        global_status = await ctx['redis'].get("system:status")
        if global_status in [b"cancelled", "cancelled"]:
            is_cancelled = True
            
        # Checa flag do lote específico no Redis
        if batch_id and not is_cancelled:
            batch_status = await ctx['redis'].get(f"batch:{batch_id}:status")
            if batch_status in [b"cancelled", "cancelled"]:
                is_cancelled = True
    except Exception as re:
        print(f"⚠️ Erro ao consultar flags de cancelamento no Redis: {re}")

    if is_cancelled:
        print(f"⚠️ Chamada para lead {payload.get('numero')} abortada: lote/sistema cancelado.")
        try:
            # Finaliza a execução individual marcando como pulada (SUCCESS por negócio, no-op)
            await supabase_async.table('workflow_executions').update({
                'status': 'SUCCESS',
                'output_data': {
                    "status": "Chamada ignorada (Lote ou sistema cancelado pelo usuário)",
                    "execution_type": "Cancelled/Skipped"
                },
                'completed_at': get_utc_now()
            }).eq('id', execution_id).execute()
        except Exception as se:
            print(f"⚠️ Erro ao atualizar cancelamento do lead no Supabase: {se}")
        return

    # Trava 2: Guardião Absoluto no Disparador (permitido apenas das 08h às 20h em dias úteis)
    now_brt = get_br_now()
    start_hour = 8
    end_hour = 20

    if now_brt.hour < start_hour or now_brt.hour >= end_hour or now_brt.weekday() >= 5:
        target_brt = now_brt.replace(hour=start_hour, minute=0, second=0, microsecond=0)
        if target_brt <= now_brt:
            target_brt += timedelta(days=1)
        while target_brt.weekday() >= 5:
            target_brt += timedelta(days=1)

        print(f"🛑 [TRAVA 2 - GUARDIÃO] Bloqueio de discagem fora de horário comercial ({now_brt.isoformat()}). Reagendando {payload.get('numero')} para {target_brt.isoformat()} BRT.")

        try:
            await supabase_async.table('workflow_executions').update({
                'status': 'PENDING',
                'input_data': {**payload, 'quando_ligar': target_brt.isoformat()}
            }).eq('id', execution_id).execute()
        except Exception as se:
            print(f"⚠️ Erro ao atualizar Supabase no bloqueio guardião: {se}")

        await ctx['redis'].enqueue_job(
            'continue_workflow_execution',
            execution_id,
            {**payload, 'quando_ligar': target_brt.isoformat()},
            _defer_until=target_brt
        )
        return

    try:
        # Atualiza status para RUNNING 
        await supabase_async.table('workflow_executions').update({'status': 'RUNNING'}).eq('id', execution_id).execute()

        # Step 2: Buscar Prompt no Supabase
        prompt_id_raw = payload.get("Prompt_id") or payload.get("prompt_id")
        if not prompt_id_raw:
            raise ValueError("Prompt_id não encontrado para busca.")

        async def fetch_prompt_logic(input_data):
            p_id = input_data.get('prompt_id')
            try:
                id_int = int(p_id)
                res = await supabase_async.table('Prompts').select('*').eq('id', id_int).execute()
            except (ValueError, TypeError):
                res = await supabase_async.table('Prompts').select('*').eq('Pormpt_Name', p_id).execute()
            
            if not res.data:
                raise ValueError(f"Prompt '{p_id}' não encontrado na tabela Prompts.")
            
            return res.data[0].get('Ligação/txt') or res.data[0].get('Prompt_Text')

        prompt_node_res = await run_step_with_retry(
            execution_id, 
            workflow_name, 
            'fetch_prompt', 
            {"prompt_id": prompt_id_raw}, 
            3,
            worker_func=fetch_prompt_logic
        )
        prompt_content = prompt_node_res['data']

        # Step 3: Formatação Automática (Async mas sem I/O pesado, usamos a lógica adaptada)
        async def format_payload_logic(input_data):
            raw_prompt = input_data.get('raw_prompt', '')
            payload_ref = input_data.get('payload_ref', {})
            
            clean_text = raw_prompt.replace('\r', '')
            
            mapping = {
                "customer_name": payload_ref.get("nome") or payload_ref.get("customer_name") or "Lead",
                "empresa": payload_ref.get("empresa") or "Empresa",
                "segmento": payload_ref.get("segmento") or "Segmento",
                "contexto": payload_ref.get("contexto") or "Contexto",
                "email": payload_ref.get("email", ""),
                "numero_do_lead": payload_ref.get("numero") or payload_ref.get("numero_do_lead", ""),
                "now": get_br_now().strftime("%d/%m/%Y %H:%M"),
                "data_atual_iso": get_utc_now()
            }
            
            for key, val in mapping.items():
                s_val = str(val)
                clean_text = clean_text.replace("{{" + key + "}}", s_val)
                clean_text = clean_text.replace("{{ " + key + " }}", s_val)
                clean_text = clean_text.replace("{" + key + "}", s_val)
                clean_text = clean_text.replace("{ " + key + " }", s_val)
            
            clean_text = strip_markdown(clean_text)
            
            return {
                "agent_prompt": clean_text,
                "applied_mapping": mapping,
                "metadata": {
                    "original_prompt_id": payload_ref.get("Prompt_id")
                }
            }

        formatted_res = await run_step_with_retry(
            execution_id, 
            workflow_name, 
            'format_payload', 
            {"raw_prompt": prompt_content, "payload_ref": payload}, 
            1,
            worker_func=format_payload_logic
        )
        final_data = formatted_res['data']

        # Step 3.5: Verificar Limite Mensal de Minutos / Pausa por Cota do Cliente (sem cache)
        async def check_minute_limit_logic(input_data):
            p = input_data.get('payload_ref', {})
            cid = p.get('client_id')
            supabase_async = await get_supabase_async()

            if (not cid or str(cid) == "master") and p.get('agent_id'):
                ag_res = await supabase_async.table("client_configurations")\
                    .select("client_id")\
                    .eq("agent_id_ligacao_whatsapp", str(p.get('agent_id')))\
                    .limit(1)\
                    .execute()
                if ag_res.data:
                    cid = str(ag_res.data[0]["client_id"])

            if not cid or str(cid) == "master":
                return {"checked": False, "aborted": False, "reason": "client_id_not_provided"}

            res = await supabase_async.table("client_configurations")\
                .select("calls_paused_by_quota, call_limit_minutes, call_consumed_minutes")\
                .eq("client_id", str(cid))\
                .execute()

            if not res.data:
                return {"checked": False, "aborted": False, "reason": "client_not_found"}

            cfg = res.data[0]
            paused = bool(cfg.get("calls_paused_by_quota"))
            limit_min = cfg.get("call_limit_minutes")
            if limit_min is None and not paused:
                return {"checked": True, "aborted": False, "limited": False}

            consumed_min = float(cfg.get("call_consumed_minutes") or 0.0)

            if paused or (limit_min is not None and consumed_min >= float(limit_min)):
                return {
                    "checked": True,
                    "aborted": True,
                    "reason": "quota_exceeded",
                    "client_id": str(cid),
                    "calls_paused_by_quota": paused,
                    "consumed_minutes": consumed_min,
                    "limit_minutes": float(limit_min) if limit_min is not None else None,
                }

            return {
                "checked": True,
                "aborted": False,
                "limited": True,
                "consumed_minutes": consumed_min,
                "limit_minutes": float(limit_min)
            }

        limit_res = await run_step_with_retry(
            execution_id,
            workflow_name,
            'pre_call_check_minute_limit',
            {"payload_ref": payload},
            1,
            worker_func=check_minute_limit_logic
        )

        if (limit_res.get('data') or {}).get('aborted'):
            await supabase_async.table('workflow_executions').update({
                'status': 'SUCCESS',
                'output_data': {
                    "status": "aborted_quota_exceeded",
                    "reason": "Limite de minutagem do plano atingido",
                    "details": limit_res.get('data')
                },
                'completed_at': get_utc_now()
            }).eq('id', execution_id).execute()
            print(f"🛑 Chamada abortada por cota excedida ({execution_id}). Finalizado como SUCCESS (aborted_quota_exceeded).", flush=True)
            return

        # Step 4: Criar Chamada na Retell AI (Substituindo request síncrono por httpx assíncrono)
        async def create_retell_call_logic(input_data):
            p = input_data.get('payload_ref', {})
            fd = input_data.get('final_data', {})
            
            api_key = os.getenv("RETELL_API_KEY")
            if not api_key:
                raise ValueError("RETELL_API_KEY não configurada no ambiente.")
            
            url = "https://api.retellai.com/v2/create-phone-call"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            }
            
            dynamic_vars = {
                "customer_name": p.get("nome"),
                "prompt": fix_mojibake(fd.get("agent_prompt") or ""),
                "now": get_utc_now(), # ISO UTC para Retell
                "contexto": p.get("contexto") or f"Empresa: {p.get('empresa') or 'Não informada'}\nSegmento: {p.get('segmento') or 'Não informado'}",
                "numero_do_lead": p.get("numero"),
                "email": p.get("email")
            }

            # Apenas envia empresa e segmento se houver valor, evitando erro 400 (must be string) na Retell AI
            if p.get("empresa"):
                dynamic_vars["empresa"] = p.get("empresa")
            if p.get("segmento"):
                dynamic_vars["segmento"] = p.get("segmento")

            agent_id = p.get("agent_id")
            if not agent_id and p.get("client_id") and str(p.get("client_id")) != "master":
                supabase_async = await get_supabase_async()
                cfg_res = await supabase_async.table("client_configurations")\
                    .select("agent_id, agent_id_ligacao_whatsapp")\
                    .eq("client_id", str(p.get("client_id")))\
                    .execute()
                if cfg_res.data:
                    cfg_row = cfg_res.data[0]
                    agent_id = cfg_row.get("agent_id") or cfg_row.get("agent_id_ligacao_whatsapp")

            if not agent_id:
                raise ValueError("agent_id obrigatório não informado no payload para override_agent_id na Retell AI.")

            default_from = (
                os.getenv("from_number")
                or os.getenv("FROM_NUMBER")
                or os.getenv("RETELL_FROM_NUMBER")
                or "iatizeia"
            )
            fallback_from = os.getenv("fallback_from_number") or os.getenv("FALLBACK_FROM_NUMBER")
            selected_from = p.get("from_number") or default_from
            circuit_breaker_open = False

            if not p.get("from_number") and fallback_from and selected_from != fallback_from:
                try:
                    import redis.asyncio as aioredis
                    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379")
                    r_client = aioredis.from_url(redis_url, decode_responses=True)
                    is_open = await r_client.get(f"trunk:circuit_open:{selected_from}")
                    await r_client.aclose()
                    if is_open:
                        selected_from = fallback_from
                        circuit_breaker_open = True
                except Exception as cb_err:
                    print(f"Aviso: falha ao checar circuit breaker no Redis: {cb_err}")

            incoming_meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
            merged_metadata = {
                **incoming_meta,
                "workflow_execution_id": execution_id,
                "workflow_name": workflow_name,
                "circuit_breaker_open": circuit_breaker_open,
                "Prompt_id": str(p.get("Prompt_id") or incoming_meta.get("Prompt_id") or ""),
            }

            retell_payload = {
                "from_number": selected_from,
                "to_number": p.get("numero"),
                "override_agent_id": agent_id,
                "metadata": merged_metadata,
                "retell_llm_dynamic_variables": dynamic_vars
            }
            
            max_retries = 5
            attempt = 0
            
            async with httpx.AsyncClient() as client:
                while attempt < max_retries:
                    response = await client.post(url, json=retell_payload, headers=headers, timeout=15.0)
                    
                    if response.status_code == 429:
                        attempt += 1
                        # Backoff exponencial com jitter (espera local) para dispersar requests
                        wait_time = (2 ** attempt) + random.randint(1, 10)
                        print(f"Rate limit (429) na Retell. Tentativa {attempt}/{max_retries}. Aguardando {wait_time}s...")
                        await asyncio.sleep(wait_time)
                        continue
                        
                    if response.status_code not in [200, 201]:
                        raise Exception(f"Erro Retell AI ({response.status_code}): {response.text} | Payload enviado: {retell_payload}")
                        
                    return response.json()
            
            raise Exception(f"Falha na Retell AI após {max_retries} tentativas de Rate Limit (429).")

        retell_res = await run_step_with_retry(
            execution_id, 
            workflow_name, 
            'create_retell_call', 
            {"payload_ref": payload, "final_data": final_data}, 
            3, # Até 3 tentativas com exponential backoff
            worker_func=create_retell_call_logic
        )

        # Finaliza Mestre
        await supabase_async.table('workflow_executions').update({
            'status': 'SUCCESS',
            'output_data': {
                "status": "Workflow finalizado com sucesso", 
                "execution_type": "Scheduled/Immediate (Redis/ARQ)",
                "call_id": retell_res['data'].get('call_id')
            },
            'completed_at': get_utc_now()
        }).eq('id', execution_id).execute()
        
        print(f"Workflow {workflow_name} ({execution_id}) processado com sucesso no worker ARQ.")

    except Exception as e:
        await supabase_async.table('workflow_executions').update({
            'status': 'FAILED',
            'error_details': str(e),
            'completed_at': get_utc_now()
        }).eq('id', execution_id).execute()
        print(f"Falha na continuação do workflow {execution_id}: {e}")

async def ingest_csv_batch(ctx, batch_id: str, csv_content: str, contexto_global: str, frequencia: float, agent_id: str, prompt_id: str, horario_inicio: str, horario_fim: str, client_id: str = None):
    """
    Worker Job:
    1. Abre o arquivo CSV de forma leve e iterativa a partir da string em memória.
    2. Registra o passo 'csv_scheduling_ingestion' em workflow_step_executions.
    3. Mapeia as colunas extras de cada linha para o contexto do lead.
    4. Enfileira o disparo de cada lead com agendamento temporal indexado no Redis.
    5. Atualiza o status mestre do lote na workflow_executions para SUCCESS ao concluir.
    """
    print(f"🚀 Iniciando processamento de lote via CSV para o lote {batch_id}...")
    supabase_async = await get_supabase_async()
    started_at = get_utc_now()
    step_full_name = "csv_scheduling_ingestion"
    
    # 1. Cria o registro do passo no Supabase
    try:
        step_record = await supabase_async.table('workflow_step_executions').insert({
            'execution_id': batch_id,
            'step_name': step_full_name,
            'status': 'RUNNING',
            'attempt': 1,
            'input_data': {
                'csv_content_len': len(csv_content),
                'frequencia': frequencia,
                'horario_inicio': horario_inicio,
                'horario_fim': horario_fim,
                'agent_id': agent_id,
                'prompt_id': prompt_id
            },
            'started_at': started_at
        }).execute()
        step_db_id = step_record.data[0]['id']
    except Exception as e:
        print(f"⚠️ Erro ao registrar passo de ingestão de CSV no Supabase: {e}")
        step_db_id = None

    try:
        # Lógica de leitura do CSV de forma leve a partir de StringIO
        leads = []
        csv_file = io.StringIO(csv_content)
        reader = csv.DictReader(csv_file)
        
        # Normaliza as chaves do dicionário para minúsculas
        fieldnames_normalized = [field.strip().lower() for field in reader.fieldnames]
        
        # Mapeamento de índices originais para normalizados
        field_map = {field.strip().lower(): field for field in reader.fieldnames}
        
        required_cols = ["numero", "nome", "email"]
        for col in required_cols:
            if col not in fieldnames_normalized:
                raise ValueError(f"Coluna obrigatória '{col}' ausente no arquivo CSV.")
        
        col_extra = [field for field in fieldnames_normalized if field not in required_cols]

        for row in reader:
            # Normaliza chaves da linha
            row_norm = {k.strip().lower(): v for k, v in row.items() if k}
            
            num_val = row_norm["numero"].strip()
            nome_val = row_norm["nome"].strip()
            
            # Validação de e-mail vazio/nulo -> fallback para "."
            email_val = row_norm.get("email", "").strip()
            if not email_val or email_val in ["", "."]:
                email_val = "."
            
            # Mapeia colunas adicionais para o contexto do lead
            contexto_lead = contexto_global or ""
            extra_parts = []
            for extra in col_extra:
                orig_key = field_map[extra]
                val = row.get(orig_key, "").strip()
                if val:
                    extra_parts.append(f"{orig_key}: {val}")
            
            if extra_parts:
                extra_str = "; ".join(extra_parts) + "; "
                if contexto_lead and not contexto_lead.endswith(" "):
                    contexto_lead += " "
                contexto_lead += extra_str
            
            leads.append({
                "numero": num_val,
                "nome": nome_val,
                "email": email_val,
                "contexto": contexto_lead
            })

        total_leads = len(leads)
        print(f"📊 Lote {batch_id} carregou {total_leads} leads do CSV. Enfileirando...")

        # 2. Enfileira temporalmente no Redis em chunks assíncronos
        from datetime import timedelta
        
        current_schedule_time = get_br_now()
        current_schedule_time = adjust_to_business_hours(current_schedule_time, horario_inicio, horario_fim)

        chunk_size = 2000
        for chunk_start in range(0, total_leads, chunk_size):
            # Verifica se o lote foi cancelado emergencialmente enquanto estamos enfileirando
            is_cancelled = False
            try:
                global_status = await ctx['redis'].get("system:status")
                batch_status = await ctx['redis'].get(f"batch:{batch_id}:status")
                if global_status in [b"cancelled", "cancelled"] or batch_status in [b"cancelled", "cancelled"]:
                    is_cancelled = True
            except Exception as re:
                print(f"⚠️ Erro ao checar cancelamento na ingestão: {re}")
                
            if is_cancelled:
                raise Exception("A ingestão do lote foi interrompida devido ao cancelamento ativado pelo usuário.")

            chunk = leads[chunk_start : chunk_start + chunk_size]
            
            enqueue_tasks = []
            for j, lead in enumerate(chunk):
                lead_index = chunk_start + j
                if lead_index > 0:
                    current_schedule_time = current_schedule_time + timedelta(seconds=frequencia)
                
                current_schedule_time = adjust_to_business_hours(current_schedule_time, horario_inicio, horario_fim)
                data_agendada = current_schedule_time
                
                lead_execution_id = str(uuid.uuid4())
                lead_payload = {
                    "workflow_name": "pre_call_processing",
                    "execution_id": lead_execution_id,
                    "numero": lead["numero"],
                    "nome": lead["nome"],
                    "email": lead["email"],
                    "agent_id": agent_id,
                    "Prompt_id": prompt_id,
                    "quando_ligar": data_agendada.isoformat(),
                    "contexto": lead["contexto"],
                    "from_batch_id": batch_id
                }
                if client_id and str(client_id) != "master":
                    lead_payload["client_id"] = str(client_id)
                
                # Enfileira passando _job_id customizado para permitir scan e deleção gradual
                enqueue_tasks.append(
                    ctx['redis'].enqueue_job(
                        'schedule_execution_node',
                        lead_execution_id,
                        lead_payload,
                        _defer_until=data_agendada + timedelta(seconds=random.randint(0, 15)),
                        _job_id=f"job:{batch_id}:{lead_execution_id}"
                    )
                )
                
            # Executa o enfileiramento das chaves no Redis em paralelo controlado
            await asyncio.gather(*enqueue_tasks)
            # Pequena pausa para liberar a CPU do worker
            await asyncio.sleep(0.1)

        # 3. Finaliza com sucesso no Supabase
        if step_db_id:
            await supabase_async.table('workflow_step_executions').update({
                'status': 'SUCCESS',
                'output_data': {
                    'status': 'CSV processado com sucesso',
                    'total_leads': total_leads,
                    'ingested_at': get_utc_now()
                },
                'completed_at': get_utc_now()
            }).eq('id', step_db_id).execute()

        await supabase_async.table('workflow_executions').update({
            'status': 'SUCCESS',
            'output_data': {
                'status': 'Processamento de lote CSV concluído',
                'total_leads': total_leads,
                'completed_at': get_utc_now()
            },
            'completed_at': get_utc_now()
        }).eq('id', batch_id).execute()

        print(f"✅ Lote {batch_id} ingerido com sucesso: {total_leads} ligações agendadas temporalmente.")

    except Exception as err:
        print(f"❌ Falha crítica ao processar lote de CSV {batch_id}: {err}")
        
        # Atualiza o passo para FAILED
        if step_db_id:
            try:
                await supabase_async.table('workflow_step_executions').update({
                    'status': 'FAILED',
                    'error_details': str(err),
                    'completed_at': get_utc_now()
                }).eq('id', step_db_id).execute()
            except Exception:
                pass
                
        # Atualiza o mestre para FAILED
        try:
            await supabase_async.table('workflow_executions').update({
                'status': 'FAILED',
                'error_details': f"Falha na ingestão do CSV: {err}",
                'completed_at': get_utc_now()
            }).eq('id', batch_id).execute()
        except Exception:
            pass

    finally:
        pass

async def clean_cancelled_jobs(ctx, batch_id: str):
    """
    Garbage Collector:
    1. Grava a flag de cancelamento do lote no Redis.
    2. Varre o ZSET arq:queue e remove fisicamente todos os agendamentos pertencentes a este lote.
    3. Deleta as chaves de metadados dos jobs em blocos (SCAN).
    """
    print(f"🧹 Iniciando limpeza física de jobs do lote cancelado {batch_id} no Redis...")
    redis_client = ctx['redis']
    
    # 1. Marca flag de bloqueio para o lote
    try:
        await redis_client.set(f"batch:{batch_id}:status", "cancelled")
    except Exception as e:
        print(f"⚠️ Erro ao gravar flag de cancelamento para lote {batch_id}: {e}")

    # 2. Expurga do ZSET arq:queue
    try:
        raw_jobs = await redis_client.zrange('arq:queue', 0, -1)
        to_remove = []
        for j in raw_jobs:
            j_str = j.decode('utf-8') if isinstance(j, bytes) else str(j)
            if j_str.startswith(f"job:{batch_id}:"):
                to_remove.append(j)
                
        if to_remove:
            chunk_size = 500
            for i in range(0, len(to_remove), chunk_size):
                chunk = to_remove[i:i + chunk_size]
                await redis_client.zrem('arq:queue', *chunk)
                await asyncio.sleep(0.01)
            print(f"🧹 Removidas {len(to_remove)} entradas da fila arq:queue para o lote {batch_id}.")
    except Exception as e:
        print(f"⚠️ Erro ao remover jobs do ZSET arq:queue: {e}")
        
    # 3. Limpeza das chaves de metadados arq:job:job:{batch_id}:*
    pattern = f"arq:job:job:{batch_id}:*"
    count = 0
    cursor = 0
    try:
        while True:
            cursor_res = await redis_client.scan(cursor=cursor, match=pattern, count=200)
            cursor = int(cursor_res[0])
            keys = cursor_res[1]
            
            if keys:
                keys_str = [k.decode('utf-8') if isinstance(k, bytes) else k for k in keys]
                await redis_client.delete(*keys_str)
                count += len(keys_str)
                await asyncio.sleep(0.01)
                
            if cursor == 0:
                break
                
        print(f"🧹 Limpeza física concluída: {count} chaves de agendamentos removidas do Redis para o lote {batch_id}.")
    except Exception as e:
        print(f"⚠️ Erro durante a varredura e limpeza de jobs cancelados no Redis: {e}")

async def update_batch_frequency(redis_client, batch_id: str, new_frequencia: float):
    """
    Atualiza a frequência de disparos de um lote em andamento.
    1. Busca no Supabase as configurações originais do lote (para obter horario_inicio e horario_fim).
    2. Busca no Redis todos os jobs pendentes daquele lote (arq:queue, job:batch_id:*).
    3. Ordena os jobs cronologicamente pelo score atual (timestamp de agendamento).
    4. Recalcula os novos timestamps usando a nova frequência a partir do horário atual (get_br_now()),
       respeitando o intervalo de horario_inicio e horario_fim.
    5. Atualiza o score de cada job no ZSET arq:queue do Redis.
    """
    supabase_async = await get_supabase_async()
    
    # 1. Busca os dados do lote
    res = await supabase_async.table('workflow_executions').select('input_data').eq('id', batch_id).execute()
    if not res.data:
        raise ValueError(f"Lote {batch_id} não encontrado no banco de dados.")
    
    input_data = res.data[0].get('input_data', {})
    horario_inicio = input_data.get('horario_inicio', '08:00')
    horario_fim = input_data.get('horario_fim', '22:00')
    
    # 2. Busca na fila do Redis os jobs pendentes do lote
    queue_name = 'arq:queue'
    raw_jobs = await redis_client.zrange(queue_name, 0, -1, withscores=True)
    
    batch_jobs = []
    for job_bytes, score in raw_jobs:
        job_id = job_bytes.decode('utf-8') if isinstance(job_bytes, bytes) else str(job_bytes)
        if job_id.startswith(f"job:{batch_id}:"):
            batch_jobs.append((job_id, score))
            
    if not batch_jobs:
        # Sem jobs pendentes
        input_data['frequencia'] = new_frequencia
        await supabase_async.table('workflow_executions').update({'input_data': input_data}).eq('id', batch_id).execute()
        return
        
    # 3. Ordena os jobs pelo score atual para manter a ordem relativa original
    batch_jobs.sort(key=lambda x: x[1])
    
    # 4. Recalcula a distribuição cronológica
    from datetime import timedelta
    
    current_schedule_time = get_br_now()
    current_schedule_time = adjust_to_business_hours(current_schedule_time, horario_inicio, horario_fim)
    
    updated_jobs = []
    for i, (job_id, _) in enumerate(batch_jobs):
        if i > 0:
            current_schedule_time = current_schedule_time + timedelta(seconds=new_frequencia)
        current_schedule_time = adjust_to_business_hours(current_schedule_time, horario_inicio, horario_fim)
        
        # Converte datetime de Brasília para Unix Timestamp em Milissegundos
        new_score = int(current_schedule_time.timestamp() * 1000)
        updated_jobs.append((job_id, new_score))
        
    # 5. Atualiza os scores no Redis via ZADD
    for job_id, new_score in updated_jobs:
        await redis_client.zadd('arq:queue', mapping={job_id: new_score})
        
    # 6. Atualiza o input_data do lote no Supabase para refletir a nova frequência
    input_data['frequencia'] = new_frequencia
    await supabase_async.table('workflow_executions').update({
        'input_data': input_data
    }).eq('id', batch_id).execute()
    
    print(f"✅ Frequência do lote {batch_id} atualizada para {new_frequencia}s. {len(updated_jobs)} jobs reagendados no Redis.")