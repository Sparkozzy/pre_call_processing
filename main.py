from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, status, Request, Header, UploadFile, File, Form, Depends
from datetime import datetime, timezone
from pydantic import BaseModel, EmailStr, field_validator
from typing import Optional, Union, Dict, Any
import logging
import os
import hmac
import time
import csv
import io
import uuid
from arq import create_pool
from arq.connections import RedisSettings
from dotenv import load_dotenv

from database import get_supabase_async
from services import get_utc_now, update_batch_frequency

import re

def validate_time_format(time_str: str) -> bool:
    """Valida se uma string está no formato HH:MM (24h)."""
    pattern = r'^([0-1]?[0-9]|2[0-3]):[0-5][0-9]$'
    return bool(re.match(pattern, time_str))

load_dotenv()

# Configuração básica de log
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
if "@" in REDIS_URL:
    protocol_user_pass, host_port = REDIS_URL.rsplit("@", 1)
    protocol_user_pass = protocol_user_pass.replace("#", "%23")
    REDIS_URL = f"{protocol_user_pass}@{host_port}"
    
WEBHOOK_API_KEY = os.getenv("WEBHOOK_API_KEY")

CLIENT_AUTH_CACHE_TTL = int(os.getenv("CLIENT_AUTH_CACHE_TTL", "600"))
_CLIENT_TOKENS_CACHE: dict[str, tuple[dict, float]] = {}
_QUOTA_CACHE_TTL = int(os.getenv("QUOTA_CACHE_TTL", "30"))
_QUOTA_PAUSED_CACHE: dict[str, tuple[bool, float]] = {}
_AGENT_CLIENT_CACHE: dict[str, tuple[Optional[str], float]] = {}


async def resolve_client_id_by_agent(agent_id: Optional[str]) -> Optional[str]:
    """Resolve client_id em client_configurations via agent_id_ligacao_whatsapp com cache de 60s."""
    if not agent_id:
        return None
    now = time.time()
    cached = _AGENT_CLIENT_CACHE.get(agent_id)
    if cached and now < cached[1]:
        return cached[0]
    try:
        supabase_async = await get_supabase_async()
        res = await supabase_async.table("client_configurations")\
            .select("client_id")\
            .eq("agent_id_ligacao_whatsapp", agent_id)\
            .limit(1)\
            .execute()
        cid = str(res.data[0]["client_id"]) if res.data else None
        _AGENT_CLIENT_CACHE[agent_id] = (cid, now + 60.0)
        return cid
    except Exception as e:
        logger.warning(f"Falha ao resolver client_id por agent_id={agent_id}: {e}")
        return None


async def is_client_quota_paused(client_id: Optional[str]) -> bool:
    """Verifica calls_paused_by_quota / limite em client_configurations com cache 30s e fail-open."""
    if not client_id or str(client_id) == "master":
        return False
    cid = str(client_id)
    now = time.time()
    cached = _QUOTA_PAUSED_CACHE.get(cid)
    if cached and now < cached[1]:
        return cached[0]
    try:
        supabase_async = await get_supabase_async()
        res = await supabase_async.table("client_configurations")\
            .select("calls_paused_by_quota, monthly_call_limit_minutes, monthly_call_consumed_minutes")\
            .eq("client_id", cid)\
            .limit(1)\
            .execute()
        paused = False
        if res.data:
            row = res.data[0]
            limit_min = row.get("monthly_call_limit_minutes")
            consumed_min = float(row.get("monthly_call_consumed_minutes") or 0.0)
            paused = bool(row.get("calls_paused_by_quota")) or (
                limit_min is not None and consumed_min >= float(limit_min)
            )
        _QUOTA_PAUSED_CACHE[cid] = (paused, now + _QUOTA_CACHE_TTL)
        return paused
    except Exception as e:
        logger.warning(f"Falha ao verificar quota para client_id={cid} (fail-open): {e}")
        return False

async def verify_api_key(x_api_key: str = Header(alias="X-API-Key")) -> dict:
    """
    Valida o header X-API-Key contra:
    1. A chave mestre interna (WEBHOOK_API_KEY) para retrocompatibilidade.
    2. O campo mindflow_api_token da tabela client_configurations no Supabase Master.
    Utiliza cache em memória com TTL configurável (padrão 600s / 10 minutos).
    """
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Header 'X-API-Key' ausente."
        )

    # 1. Validação da Chave Mestre
    if WEBHOOK_API_KEY and hmac.compare_digest(x_api_key, WEBHOOK_API_KEY):
        return {
            "is_master": True,
            "client_id": "master",
            "client_name": "MindFlow Internal",
            "prompt_id": None,
            "agent_id_ligacao_whatsapp": None
        }

    # 2. Verificação no Cache em Memória
    now = time.time()
    if x_api_key in _CLIENT_TOKENS_CACHE:
        client_data, expire_at = _CLIENT_TOKENS_CACHE[x_api_key]
        if now < expire_at:
            return client_data

    # 3. Consulta Assíncrona no Supabase Master (client_configurations)
    try:
        supabase_async = await get_supabase_async()
        res = await supabase_async.table("client_configurations")\
            .select("client_id, client_name, mindflow_api_token, prompt_id, agent_id_ligacao_whatsapp")\
            .eq("mindflow_api_token", x_api_key)\
            .execute()

        if res.data and len(res.data) > 0:
            row = res.data[0]
            token_in_db = row.get("mindflow_api_token")
            if token_in_db and hmac.compare_digest(str(token_in_db), x_api_key):
                client_data = {
                    "is_master": False,
                    "client_id": str(row.get("client_id")),
                    "client_name": row.get("client_name"),
                    "prompt_id": row.get("prompt_id"),
                    "agent_id_ligacao_whatsapp": row.get("agent_id_ligacao_whatsapp")
                }
                _CLIENT_TOKENS_CACHE[x_api_key] = (client_data, now + CLIENT_AUTH_CACHE_TTL)
                return client_data
    except Exception as e:
        logger.error(f"Erro ao validar token no Supabase Master: {e}")

    # Não autenticado
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="API Key inválida ou revogada. Verifique o header 'X-API-Key'."
    )

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Gerencia a conexão com o banco de dados Redis durando o ciclo de vida da API."""
    if not WEBHOOK_API_KEY:
        logger.warning("⚠️ WEBHOOK_API_KEY não configurada! O endpoint ficará desprotegido.")
    logger.info("Tentando conectar ao banco de filas Redis...")
    app.state.redis = await create_pool(RedisSettings.from_dsn(REDIS_URL))
    logger.info("Conectado ao Redis com suporte ARQ.")
    yield
    await app.state.redis.close()

app = FastAPI(title="Webhook Integration API", lifespan=lifespan)

class WebhookPayload(BaseModel):
    """
    Esquema de entrada para o webhook com suporte a fila persistente.
    """
    workflow_name: str
    execution_id: str
    numero: str
    nome: str
    email: str
    client_id: Optional[Union[str, int]] = None
    agent_id: Optional[str] = None
    Prompt_id: Optional[str] = None
    quando_ligar: Optional[str] = None # ISO 8601 string
    empresa: Optional[str] = None
    segmento: Optional[str] = None
    contexto: Optional[str] = None
    from_number: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

    @field_validator('client_id', mode='before')
    @classmethod
    def clean_client_id(cls, v):
        if v is not None:
            return str(v).strip()
        return None

    @field_validator('email', mode='before')
    @classmethod
    def clean_email(cls, v):
        if v is None:
            return "."
        if isinstance(v, str):
            v_stripped = v.strip()
            if v_stripped in ("", "."):
                return "."
            # Limpa espaços e pontuação indevida no fim do e-mail
            v_cleaned = v_stripped.rstrip('. ,;')
            if "@" not in v_cleaned:
                raise ValueError("E-mail inválido. Deve conter '@' ou ser '.' / vazio.")
            return v_cleaned
        return v

    @field_validator('nome', mode='before')
    @classmethod
    def clean_nome(cls, v):
        if isinstance(v, str):
            # Higieniza caracteres extras deixados nos nomes frequentemente (pontos na extração)
            return v.strip(' .-_,;')
        return v

@app.post("/webhook", status_code=status.HTTP_202_ACCEPTED)
async def receive_webhook(
    request: Request,
    payload: WebhookPayload,
    auth_info: dict = Depends(verify_api_key)
):
    """
    Endpoint de recepção:
    1. Autentica via X-API-Key header (chave mestre ou token multi-tenant do cliente).
    2. Resolução dinâmica de parâmetros (Prompt_id e agent_id baseados no client_configurations se omitidos).
    3. Valida regras de negócio (Pydantic / E.164).
    4. Cria registro Master no Supabase.
    5. Delega o payload inteiro para a fila do Redis via ARQ. O worker vai processar os passos do nó assincronamente.
    """
    # 0. Resolução inteligente de client_id, Prompt_id e agent_id
    effective_client_id = payload.client_id or (auth_info.get("client_id") if not auth_info.get("is_master") else None)
    if not effective_client_id and payload.agent_id:
        effective_client_id = await resolve_client_id_by_agent(payload.agent_id)

    if effective_client_id and str(effective_client_id) != "master":
        if await is_client_quota_paused(str(effective_client_id)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Limite de minutagem do plano atingido para client_id={effective_client_id} (quota_exceeded)."
            )

    # Se Prompt_id ou agent_id estiverem ausentes e temos um client_id
    if (not payload.Prompt_id or not payload.agent_id) and effective_client_id:
        client_prompt = auth_info.get("prompt_id")
        client_agent = auth_info.get("agent_id_ligacao_whatsapp")

        # Se veio via chave master mas informou client_id no payload, busca na tabela do Supabase
        if (not client_prompt or not client_agent) and auth_info.get("is_master"):
            try:
                supabase_async = await get_supabase_async()
                c_res = await supabase_async.table("client_configurations")\
                    .select("client_id, client_name, prompt_id, agent_id_ligacao_whatsapp")\
                    .eq("client_id", str(effective_client_id))\
                    .execute()
                if c_res.data and len(c_res.data) > 0:
                    c_row = c_res.data[0]
                    client_prompt = c_row.get("prompt_id")
                    client_agent = c_row.get("agent_id_ligacao_whatsapp")
                    if not auth_info.get("client_name"):
                        auth_info["client_name"] = c_row.get("client_name")
            except Exception as e:
                logger.warning(f"Erro ao buscar client_configurations para client_id {effective_client_id}: {e}")

        if not payload.Prompt_id and client_prompt:
            payload.Prompt_id = str(client_prompt)
        if not payload.agent_id and client_agent:
            payload.agent_id = str(client_agent)

    # Validação obrigatória de Prompt_id
    if not payload.Prompt_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Prompt_id ausente. Envie 'Prompt_id' no payload ou configure 'prompt_id' para este cliente em client_configurations."
        )
    
    if not payload.numero.startswith("+"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O número de telefone deve começar com o sinal de '+'"
        )

    # 1.1 Validação Rigorosa de Fuso Horário
    if payload.quando_ligar:
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(payload.quando_ligar.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                raise ValueError("Fuso horário ausente")
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="O campo 'quando_ligar' deve conter fuso horário válido (Ex: -03:00 ou Z)."
            )

    # 2. Criação do Registro Mestre (Rastreabilidade EDW) usando Client Assíncrono do SDK Supabase
    payload_dict = payload.model_dump() if hasattr(payload, 'model_dump') else payload.dict()
    if effective_client_id and effective_client_id != "master":
        payload_dict["client_id"] = str(effective_client_id)
        if auth_info.get("client_name"):
            payload_dict["client_name"] = auth_info["client_name"]

    master_data = {
        'workflow_name': payload.workflow_name,
        'trigger_event_id': payload.execution_id,
        'status': 'PENDING',
        'input_data': payload_dict,
        'started_at': get_utc_now()
    }

    try:
        supabase_async = await get_supabase_async()
        response = await supabase_async.table('workflow_executions').insert(master_data).execute()
        db_execution_id = response.data[0]['id']
    except Exception as e:
        logger.error(f"Erro ao criar registro mestre: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro ao registrar workflow no banco de dados."
        )

    # 3. Delega para a fila do worker (arq) e libera imediatamente o processo
    await request.app.state.redis.enqueue_job('schedule_execution_node', db_execution_id, payload_dict)

    # 4. Sucesso de Recepção (202 - Accepted)
    return {
        "status": "success",
        "message": "Webhook aceito, registro mestre criado e delegado para a fila persistente.",
        "execution_db_id": db_execution_id
    }

@app.post("/webhook/csv", status_code=status.HTTP_200_OK)
async def receive_csv_webhook(
    request: Request,
    file: UploadFile = File(...),
    horario_inicio: str = Form(...),
    horario_fim: str = Form(...),
    contexto: Optional[str] = Form(None),
    frequencia: float = Form(...),
    agent_id: str = Form(...),
    prompt_id: str = Form(...),
    data_inicio: Optional[str] = Form(None),
    client_id: Optional[str] = Form(None),
    auth_info: dict = Depends(verify_api_key)
):
    """
    Endpoint para recepção e agendamento de chamadas a partir de arquivos CSV:
    1. Autentica via X-API-Key (Depends verify_api_key).
    2. Valida parâmetros globais e estrutura do CSV em streaming.
    3. Cria registro de lote sob workflow 'csv_scheduling' em workflow_executions.
    4. Salva temporariamente o arquivo CSV localmente.
    5. Enfileira a ingestão em background no worker (ingest_csv_batch) e retorna 200 OK.
    """
        
    effective_client_id = client_id or (auth_info.get("client_id") if not auth_info.get("is_master") else None)
    if not effective_client_id and agent_id:
        effective_client_id = await resolve_client_id_by_agent(agent_id)

    if effective_client_id and str(effective_client_id) != "master":
        if await is_client_quota_paused(str(effective_client_id)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Limite de minutagem do plano atingido para client_id={effective_client_id} (quota_exceeded)."
            )

    # 1. Validação dos Parâmetros Globais
    if frequencia < 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A frequência não pode ser nula e nem menor que 1 segundo."
        )
        
    if not validate_time_format(horario_inicio):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O campo 'horario_inicio' deve estar no formato HH:MM (ex: 08:00)."
        )
    if not validate_time_format(horario_fim):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O campo 'horario_fim' deve estar no formato HH:MM (ex: 22:00)."
        )
        
    h_ini_hour, h_ini_min = map(int, horario_inicio.split(":"))
    h_fim_hour, h_fim_min = map(int, horario_fim.split(":"))
    if (h_ini_hour * 60 + h_ini_min) >= (h_fim_hour * 60 + h_fim_min):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O horário de início deve ser menor que o horário de fim."
        )

    defer_until_dt = None
    if data_inicio:
        try:
            dt = datetime.fromisoformat(data_inicio.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                raise ValueError("Fuso horário ausente.")
            defer_until_dt = dt.astimezone(timezone.utc)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="O campo 'data_inicio' deve estar no formato ISO 8601 com fuso horário (Ex: 2026-12-07T08:00:00-03:00)."
            )
        
    # 2. Leitura e validação síncrona do CSV em fluxo
    try:
        contents = await file.read()
        try:
            text_content = contents.decode('utf-8')
        except UnicodeDecodeError:
            text_content = contents.decode('latin-1')
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Não foi possível ler o arquivo enviado. Certifique-se de que é um CSV válido. Detalhes: {e}"
        )
        
    csv_file = io.StringIO(text_content)
    reader = csv.reader(csv_file)
    
    try:
        header = next(reader)
    except StopIteration:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O arquivo CSV enviado está vazio."
        )
        
    # Normaliza cabeçalhos (limpa espaços e minúsculas)
    header_normalized = [col.strip().lower() for col in header]
    required_columns = ["numero", "nome", "email"]
    
    for col in required_columns:
        if col not in header_normalized:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Validação estrutural falhou: Coluna obrigatória '{col}' ausente no cabeçalho do CSV."
            )
            
    num_idx = header_normalized.index("numero")
    nome_idx = header_normalized.index("nome")
    email_idx = header_normalized.index("email")
    
    row_count = 0
    # Validação rápida de linhas para assegurar campos obrigatórios e formato de telefone
    for row_num, row in enumerate(reader, start=2):
        if not row:
            continue
        if len(row) <= max(num_idx, nome_idx, email_idx):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Erro na linha {row_num} do CSV: Quantidade de colunas é menor do que a esperada."
            )
            
        numero_val = row[num_idx].strip()
        nome_val = row[nome_idx].strip()
        
        if not numero_val:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Erro na linha {row_num} do CSV: O campo 'numero' não pode ser vazio."
            )
        if not nome_val:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Erro na linha {row_num} do CSV: O campo 'nome' não pode ser vazio."
            )
        if not numero_val.startswith("+"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Erro na linha {row_num} do CSV: O número '{numero_val}' deve iniciar com '+' contendo o DDI (Ex: +55...)."
            )
        row_count += 1

    if row_count == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O arquivo CSV não contém nenhuma linha de dados para processar."
        )

    # 3. Criação do Registro de Lote no Supabase (workflow_executions com workflow_name='csv_scheduling')
    batch_uuid = str(uuid.uuid4())
    master_data = {
        'id': batch_uuid,
        'workflow_name': 'csv_scheduling',
        'status': 'RUNNING',
        'input_data': {
            'contexto': contexto,
            'frequencia': frequencia,
            'horario_inicio': horario_inicio,
            'horario_fim': horario_fim,
            'agent_id': agent_id,
            'prompt_id': prompt_id,
            'data_inicio': data_inicio,
            'client_id': str(effective_client_id) if effective_client_id and str(effective_client_id) != "master" else None,
            'file_name': file.filename,
            'total_leads': row_count
        },
        'started_at': get_utc_now()
    }
    
    try:
        supabase_async = await get_supabase_async()
        await supabase_async.table('workflow_executions').insert(master_data).execute()
    except Exception as e:
        logger.error(f"Erro ao registrar execução de lote no Supabase: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro interno ao registrar lote de disparos no banco de dados."
        )

    # 4. Enfileira o job de ingestão no Redis passando o conteúdo de texto do CSV diretamente (em memória)
    enqueue_kwargs = {}
    if defer_until_dt and defer_until_dt > datetime.now(timezone.utc):
        enqueue_kwargs['_defer_until'] = defer_until_dt

    if effective_client_id and str(effective_client_id) != "master":
        await request.app.state.redis.set(f"batch:{batch_uuid}:client_id", str(effective_client_id))

    await request.app.state.redis.enqueue_job(
        'ingest_csv_batch', 
        batch_uuid, 
        text_content, 
        contexto, 
        frequencia, 
        agent_id, 
        prompt_id,
        horario_inicio,
        horario_fim,
        str(effective_client_id) if effective_client_id and str(effective_client_id) != "master" else None,
        **enqueue_kwargs
    )

    return {
        "status": "success",
        "message": "Arquivo CSV validado com sucesso e enfileirado para processamento assíncrono.",
        "batch_id": batch_uuid,
        "total_leads": row_count
    }

@app.post("/webhook/csv/cancel", status_code=status.HTTP_200_OK)
async def cancel_csv_webhook(
    request: Request,
    batch_id: Optional[str] = Form(None),
    client_id: Optional[str] = Form(None),
    auth_info: dict = Depends(verify_api_key)
):
    """
    Endpoint para cancelamento emergencial (Kill Switch):
    1. Se 'batch_id' for informado, cancela apenas esse lote.
    2. Se 'client_id' for informado, cancela apenas os lotes ativos daquele cliente.
    3. Se nenhum for informado, cancela TODOS os lotes ativos globais (Panic Button).
    """

    supabase_async = await get_supabase_async()

    if batch_id:
        # Cancelamento específico de um lote
        # 1. Grava flag rápida de bloqueio no Redis
        await request.app.state.redis.set(f"batch:{batch_id}:status", "cancelled")
        
        # 2. Atualiza status no Supabase
        try:
            await supabase_async.table('workflow_executions').update({
                'status': 'FAILED',
                'error_details': 'Lote de disparos cancelado pelo usuário via endpoint de interrupção.',
                'completed_at': get_utc_now()
            }).eq('id', batch_id).execute()
        except Exception as e:
            logger.error(f"Erro ao atualizar status do cancelamento no Supabase para lote {batch_id}: {e}")

        # 3. Enfileira o Garbage Collector (limpeza gradual das chaves do Redis)
        await request.app.state.redis.enqueue_job('clean_cancelled_jobs', batch_id)

        return {
            "status": "success",
            "message": f"Interrupção do lote {batch_id} ativada. Novos disparos foram bloqueados com sucesso.",
            "batch_id": batch_id
        }
    elif client_id:
        cancelled_count = 0
        cancelled_batches = []
        try:
            active_batches_response = await supabase_async.table('workflow_executions')\
                .select('id, input_data')\
                .eq('workflow_name', 'csv_scheduling')\
                .in_('status', ['RUNNING', 'PENDING'])\
                .execute()

            batch_ids = [
                b['id'] for b in (active_batches_response.data or [])
                if str((b.get('input_data') or {}).get('client_id') or '') == str(client_id)
            ]
            if batch_ids:
                await supabase_async.table('workflow_executions').update({
                    'status': 'FAILED',
                    'error_details': f'Lote cancelado automaticamente por limite de minutagem do cliente {client_id} (quota_exceeded).',
                    'completed_at': get_utc_now()
                }).in_('id', batch_ids).execute()

                for b_id in batch_ids:
                    await request.app.state.redis.set(f"batch:{b_id}:status", "cancelled")
                    await request.app.state.redis.enqueue_job('clean_cancelled_jobs', b_id)
                cancelled_count = len(batch_ids)
                cancelled_batches = batch_ids
        except Exception as e:
            logger.error(f"Erro ao cancelar lotes do client_id={client_id}: {e}")

        return {
            "status": "success",
            "message": f"Lotes ativos do cliente {client_id} suspensos ({cancelled_count} lotes).",
            "client_id": str(client_id),
            "cancelled_batches_count": cancelled_count,
            "cancelled_batches": cancelled_batches
        }
    else:
        # Cancelamento de Todos os Lotes Ativos
        # Cancela individualmente cada lote ativo no Supabase e expurga seus agendamentos no Redis,
        # sem bloquear requisições individuais do formulário.
        cancelled_count = 0
        try:
            active_batches_response = await supabase_async.table('workflow_executions')\
                .select('id')\
                .eq('workflow_name', 'csv_scheduling')\
                .in_('status', ['RUNNING', 'PENDING'])\
                .execute()
                
            batch_ids = [b['id'] for b in active_batches_response.data] if active_batches_response.data else []
            if batch_ids:
                # 1. Atualiza todos os lotes ativos para FAILED no Supabase
                await supabase_async.table('workflow_executions').update({
                    'status': 'FAILED',
                    'error_details': 'Lote de disparos cancelado pelo usuário.',
                    'completed_at': get_utc_now()
                }).in_('id', batch_ids).execute()
                
                # 2. Marca flag e enfileira a limpeza de jobs no Redis para cada lote
                for b_id in batch_ids:
                    await request.app.state.redis.set(f"batch:{b_id}:status", "cancelled")
                    await request.app.state.redis.enqueue_job('clean_cancelled_jobs', b_id)
                cancelled_count = len(batch_ids)
        except Exception as e:
            logger.error(f"Erro ao realizar cancelamento de lotes no Supabase: {e}")

        return {
            "status": "success",
            "message": f"Todos os disparos de lotes ativos foram suspensos ({cancelled_count} lotes). As chamadas individuais via formulário continuam operando normalmente.",
            "cancelled_batches_count": cancelled_count
        }

class UpdateFrequencyPayload(BaseModel):
    batch_id: str
    frequencia: float

@app.post("/webhook/csv/update-frequency", status_code=status.HTTP_200_OK)
async def update_frequency(
    request: Request,
    payload: UpdateFrequencyPayload,
    auth_info: dict = Depends(verify_api_key)
):
    """
    Endpoint para alteração dinâmica da frequência de disparos de um lote ativo:
    1. Autentica via X-API-Key.
    2. Valida o novo valor de frequência.
    3. Reordena e altera os scores (timestamps de agendamento) de todos os jobs pendentes no Redis.
    """
    if payload.frequencia < 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A frequência não pode ser menor que 1 segundo."
        )

    try:
        await update_batch_frequency(request.app.state.redis, payload.batch_id, payload.frequencia)
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(ve)
        )
    except Exception as e:
        logger.error(f"Erro ao atualizar frequência do lote {payload.batch_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Erro interno ao atualizar a frequência: {e}"
        )

    return {
        "status": "success",
        "message": f"Frequência do lote {payload.batch_id} atualizada para {payload.frequencia}s com sucesso."
    }

@app.get("/webhook/csv/active", status_code=status.HTTP_200_OK)
async def list_active_batches(
    request: Request,
    auth_info: dict = Depends(verify_api_key)
):
    """
    Lista todos os lotes (batches) de CSV ativos (com status RUNNING ou PENDING)
    e retorna suas configurações e número de leads ainda pendentes na fila do Redis.
    """
    supabase_async = await get_supabase_async()
    
    # 1. Busca os lotes ativos no Supabase
    try:
        response = await supabase_async.table('workflow_executions')\
            .select('id, status, input_data, started_at')\
            .eq('workflow_name', 'csv_scheduling')\
            .in_('status', ['RUNNING', 'PENDING'])\
            .order('started_at', desc=True)\
            .execute()
        active_batches = response.data or []
    except Exception as e:
        logger.error(f"Erro ao buscar lotes ativos no Supabase: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro ao consultar banco de dados."
        )

    # 2. Varre o Redis para contar os jobs pendentes de cada lote
    redis_client = request.app.state.redis
    queue_name = 'arq:queue'
    queue_exists = await redis_client.exists(queue_name)
    
    batch_counts = {}
    if queue_exists:
        raw_jobs = await redis_client.zrange(queue_name, 0, -1)
        for job_bytes in raw_jobs:
            job_id = job_bytes.decode('utf-8') if isinstance(job_bytes, bytes) else str(job_bytes)
            if job_id.startswith("job:"):
                parts = job_id.split(":")
                if len(parts) >= 2:
                    b_id = parts[1]
                    batch_counts[b_id] = batch_counts.get(b_id, 0) + 1

    # 3. Consolida as informações
    result = []
    for batch in active_batches:
        batch_id = batch.get('id')
        if not batch_id:
            continue
        input_data = batch.get('input_data') or {}
        
        config = {
            "frequencia": input_data.get("frequencia"),
            "horario_inicio": input_data.get("horario_inicio"),
            "horario_fim": input_data.get("horario_fim"),
            "agent_id": input_data.get("agent_id"),
            "prompt_id": input_data.get("prompt_id"),
            "file_name": input_data.get("file_name"),
            "total_leads_csv": input_data.get("total_leads")
        }
        
        result.append({
            "batch_id": batch_id,
            "status_supabase": batch.get('status'),
            "started_at": batch.get('started_at'),
            "config": config,
            "leads_pendentes_fila": batch_counts.get(batch_id, 0)
        })

    return {
        "status": "success",
        "active_batches": result
    }

@app.get("/webhook/debug/redis")
async def debug_redis(
    request: Request,
    auth_info: dict = Depends(verify_api_key)
):
    """
    Diagnostic endpoint to view keys and enqueued jobs in Redis.
    """
    
    from datetime import datetime, timezone
    import zoneinfo
    
    br_tz = zoneinfo.ZoneInfo("America/Sao_Paulo")
    
    redis_client = request.app.state.redis
    keys = await redis_client.keys("*")
    keys_str = [k.decode('utf-8') if isinstance(k, bytes) else str(k) for k in keys]
    
    queue_name = 'arq:queue'
    queue_exists = await redis_client.exists(queue_name)
    
    jobs_in_queue = []
    batch_counts = {}
    
    if queue_exists:
        raw_jobs = await redis_client.zrange(queue_name, 0, -1, withscores=True)
        for job_bytes, score in raw_jobs:
            job_id = job_bytes.decode('utf-8') if isinstance(job_bytes, bytes) else str(job_bytes)
            
            # Group by batch_id if job_id is like "job:batch_id:lead_id"
            if job_id.startswith("job:"):
                parts = job_id.split(":")
                if len(parts) >= 2:
                    b_id = parts[1]
                    batch_counts[b_id] = batch_counts.get(b_id, 0) + 1
            
            job_key = f"arq:job:{job_id}"
            job_data = await redis_client.get(job_key)
            
            job_info = {
                "job_id": job_id,
                "score_raw": score,
                "score_datetime_utc": datetime.fromtimestamp(score / 1000, tz=timezone.utc).isoformat() if score else None,
                "has_data": job_data is not None
            }
            jobs_in_queue.append(job_info)
            
    return {
        "server_time_utc": datetime.now(timezone.utc).isoformat(),
        "server_time_br": datetime.now(br_tz).isoformat(),
        "total_keys": len(keys_str),
        "queue_exists": queue_exists,
        "jobs_in_queue_count": len(jobs_in_queue),
        "batch_counts": batch_counts,
        "jobs_in_queue_sample": jobs_in_queue[:20]
    }

@app.get("/health")
@app.get("/health/live")
async def health_check():
    return {"status": "ok", "service": "pre_call_processing"}

@app.get("/health/ready")
async def health_ready(request: Request):
    import asyncio
    from fastapi.responses import JSONResponse
    try:
        redis = getattr(request.app.state, "redis", None)
        if redis is None:
            return JSONResponse(status_code=503, content={"status": "not_ready", "service": "pre_call_processing", "error": "Redis pool not initialized"})
        await asyncio.wait_for(redis.ping(), timeout=2.0)
        hb = await asyncio.wait_for(redis.get("worker:heartbeat:pre_call_processing"), timeout=2.0)
        if not hb:
            return JSONResponse(status_code=503, content={"status": "not_ready", "service": "pre_call_processing", "reason": "worker_heartbeat_missing"})
        return {"status": "ready", "service": "pre_call_processing", "worker_heartbeat": hb.decode() if isinstance(hb, bytes) else hb}
    except Exception as e:
        return JSONResponse(status_code=503, content={"status": "not_ready", "service": "pre_call_processing", "error": str(e)})


async def _notify_sentinel(request: Request, exc: Exception) -> None:
    try:
        import os
        import httpx
        from datetime import datetime, timezone
        sentinel_url = os.getenv("SENTINEL_URL", "https://sentinel-sentinel-api.bkpxmb.easypanel.host").rstrip("/")
        api_key = os.getenv("SENTINEL_API_KEY", os.getenv("WEBHOOK_API_KEY", ""))
        client_id = request.path_params.get("client_id") or request.query_params.get("client_id")
        payload = {
            "service": "pre_call_processing",
            "endpoint": str(request.url.path),
            "client_id": str(client_id) if client_id else None,
            "error_type": type(exc).__name__,
            "error_message": str(exc)[:500],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        headers = {"x-api-key": api_key} if api_key else {}
        async with httpx.AsyncClient(timeout=2.5) as client:
            await client.post(f"{sentinel_url}/api/v1/alerts", json=payload, headers=headers)
    except Exception:
        pass


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    from fastapi.responses import JSONResponse
    await _notify_sentinel(request, exc)
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})

# Para rodar a API:
# uvicorn main:app --reload

# Para rodar o Worker de filas em outro terminal na mesma pasta:
# arq worker.WorkerSettings