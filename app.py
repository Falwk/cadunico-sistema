from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_file, flash, abort
import sqlite3
import os
import io
import re
from datetime import datetime, date, timezone, timedelta
import openpyxl
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter
from werkzeug.security import generate_password_hash, check_password_hash
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.platypus import Image as RLImage
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.lib import colors as rl_colors

app = Flask(__name__)
app.secret_key = os.environ.get('CADUNICO_SECRET', 'cadunico2026secretkey_dev_only')
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=45),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=bool(os.environ.get('RENDER') or os.environ.get('DYNO')),
)

@app.template_filter('format_numero')
def _format_numero_filter(val):
    """Formata números com separador de milhar brasileiro (ex: 11.842)."""
    try:
        n = int(val)
        return f"{n:,}".replace(',', '.')
    except Exception:
        return val

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGOS_DIR = os.path.join(BASE_DIR, 'static', 'logos')

# ---------------------------------------------------------------------------
# Utilitários de Segurança (Rate Limiting, Senhas Fortes e RBAC)
# ---------------------------------------------------------------------------
import hmac

_rate_limit_store = {}

def _check_rate_limit(key: str, max_requests: int = 15, window_seconds: int = 60) -> bool:
    """Controla limite de requisições por IP ou rota em memória para proteção contra brute-force/scraping."""
    import time
    agora = time.time()
    historico = _rate_limit_store.get(key, [])
    historico = [t for t in historico if agora - t < window_seconds]
    if len(historico) >= max_requests:
        _rate_limit_store[key] = historico
        return False
    historico.append(agora)
    _rate_limit_store[key] = historico
    return True

def _validar_senha_forte(senha: str) -> tuple[bool, str]:
    """Valida requisitos de segurança para senhas fortes: mínimo 8 caracteres com letras e números."""
    if not senha or len(senha) < 8:
        return False, "A senha deve conter no mínimo 8 caracteres."
    tem_letra = any(c.isalpha() for c in senha)
    tem_numero = any(c.isdigit() for c in senha)
    if not (tem_letra and tem_numero):
        return False, "A senha deve conter letras e números para maior segurança."
    senhas_faceis = {'12345678', 'admin123', 'senha123', 'cadunico', 'tomeacu2026', 'password', '10203040'}
    if senha.lower() in senhas_faceis:
        return False, "Esta senha é muito comum e previsível. Crie uma senha mais segura."
    return True, ""

# ---------------------------------------------------------------------------
# Camada de banco de dados — SQLite (local) ou PostgreSQL (produção)
# ---------------------------------------------------------------------------
# Se a variável DATABASE_URL existir (Railway/Render), usa PostgreSQL.
# Caso contrário, usa SQLite local — zero configuração para desenvolvimento.

DATABASE_URL = os.environ.get('DATABASE_URL', '')
_DB_PATH = os.path.join(BASE_DIR, 'database.db')
_USE_PG = bool(DATABASE_URL)
_PG_FAILED = False

if _USE_PG:
    if DATABASE_URL.startswith('postgres://'):
        DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        _USE_PG = False
        import sqlite3
else:
    import sqlite3


def _is_pg():
    return _USE_PG and not _PG_FAILED


class _Placeholder:
    def __str__(self):
        return '%s' if _is_pg() else '?'
    def __add__(self, other):
        return str(self) + str(other)
    def __radd__(self, other):
        return str(other) + str(self)

PH = _Placeholder()

# Fuso horário de Belém (UTC-3) — usado para determinar o ano da numeração VD
_TZ_BELEM = timezone(timedelta(hours=-3))


def _adapt_sql(sql: str) -> str:
    """Converte placeholders ? para %s quando usando PostgreSQL."""
    if _is_pg():
        return sql.replace('?', '%s')
    return sql


def _conectar_pg_url(url):
    """Conecta ao PostgreSQL tratando de forma segura URLs com senhas complexas, SSL e erros de codificação no Windows."""
    if not url:
        raise ValueError("URL do banco vazia")
    url = url.strip()
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    import psycopg2
    import psycopg2.extras
    import urllib.parse

    user = None
    password = None
    host = None
    port = 5432
    dbname = "postgres"

    try:
        if url.count('@') >= 1 and '://' in url:
            scheme_idx = url.find('://')
            rest = url[scheme_idx+3:]
            last_at_idx = rest.rfind('@')
            user_pass = rest[:last_at_idx]
            host_db = rest[last_at_idx+1:]
            
            if ':' in user_pass:
                user, password = user_pass.split(':', 1)
                password = urllib.parse.unquote(password)
            else:
                user = user_pass

            if '/' in host_db:
                host_port, dbname = host_db.split('/', 1)
                if '?' in dbname:
                    dbname = dbname.split('?')[0]
            else:
                host_port = host_db

            if ':' in host_port:
                host, port_str = host_port.split(':', 1)
                port = int(port_str)
            else:
                host = host_port
    except Exception:
        pass

    # 1. Tentativa via parâmetros explícitos com TCP Keepalive para estabilidade no Render/Supabase
    if host and user and password:
        try:
            return psycopg2.connect(
                host=host,
                port=port,
                user=user,
                password=password,
                dbname=dbname,
                sslmode='require',
                cursor_factory=psycopg2.extras.RealDictCursor,
                connect_timeout=15,
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=5,
            )
        except Exception as ex_kw:
            app.logger.warning(f"[BANCO PG] Tentativa via parâmetros diretos falhou ({ex_kw}), tentando URL completa...")

    # 2. Tentativa via URL DSN
    try:
        url_conn = url
        if 'sslmode' not in url_conn.lower():
            delim = '&' if '?' in url_conn else '?'
            url_conn += f"{delim}sslmode=require"
        return psycopg2.connect(
            url_conn,
            cursor_factory=psycopg2.extras.RealDictCursor,
            connect_timeout=15,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
        )
    except Exception as ex_url:
        app.logger.error(f"[BANCO PG] Falha total na conexão PostgreSQL: {ex_url}")
        raise ex_url


# Pool de conexões persistente para PostgreSQL (evita handshake SSL a cada clique)
import threading as _threading_pool
_PG_POOL_LIST = []
_PG_POOL_LOCK = _threading_pool.Lock()
_PG_POOL_MAX = 6


class _PooledPGConn:
    """Wrapper transparente de conexão PostgreSQL que devolve a conexão ao pool no .close()."""
    def __init__(self, raw_conn):
        object.__setattr__(self, '_conn', raw_conn)
        object.__setattr__(self, '_returned', False)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, '_conn'), name)

    def __setattr__(self, name, value):
        if name in ('_conn', '_returned'):
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, '_conn'), name, value)

    def close(self):
        if object.__getattribute__(self, '_returned'):
            return
        object.__setattr__(self, '_returned', True)
        raw = object.__getattribute__(self, '_conn')
        try:
            if getattr(raw, 'closed', 1) == 0:
                if not getattr(raw, 'autocommit', False):
                    try:
                        raw.rollback()
                    except Exception:
                        pass
                try:
                    raw.autocommit = False
                except Exception:
                    pass
                with _PG_POOL_LOCK:
                    if len(_PG_POOL_LIST) < _PG_POOL_MAX:
                        _PG_POOL_LIST.append(raw)
                        return
            raw.close()
        except Exception:
            try:
                raw.close()
            except Exception:
                pass


def _obter_conexao_pg():
    """Obtém uma conexão ativa do pool ou cria uma nova se necessário."""
    while True:
        raw = None
        with _PG_POOL_LOCK:
            if _PG_POOL_LIST:
                raw = _PG_POOL_LIST.pop()
        if raw is None:
            break
        try:
            if getattr(raw, 'closed', 1) == 0:
                return _PooledPGConn(raw)
        except Exception:
            pass
        try:
            raw.close()
        except Exception:
            pass
    return _PooledPGConn(_conectar_pg_url(DATABASE_URL))


def get_db():
    """Retorna uma conexão com o banco configurado (PostgreSQL com Pool ou SQLite com WAL)."""
    global _USE_PG, _PG_FAILED
    if _USE_PG and not _PG_FAILED:
        for tentativa in range(2):
            try:
                return _obter_conexao_pg()
            except Exception as e:
                err_msg = str(e)
                app.logger.warning(f"[BANCO] Tentativa {tentativa+1} ao PostgreSQL falhou ({err_msg}).")
                if tentativa == 0:
                    import time
                    time.sleep(0.4)

        # Fallback para SQLite APENAS se o arquivo database.db realmente existir e tiver dados
        if os.path.isfile(_DB_PATH) and os.path.getsize(_DB_PATH) > 10000:
            app.logger.warning(f"[BANCO] Alternando para SQLite local ({_DB_PATH}) pois a base existe.")
            _PG_FAILED = True
        else:
            app.logger.error("[BANCO] Conexão PostgreSQL falhou e SQLite local não possui base existente.")
            return _obter_conexao_pg()

    import sqlite3
    conn = sqlite3.connect(_DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return conn


def _lastrowid(conn):
    """Retorna o ID do último INSERT (compatível com ambos os bancos)."""
    if _is_pg():
        return None  # PostgreSQL usa RETURNING na query
    else:
        return conn.cursor().lastrowid if hasattr(conn, 'cursor') else None


class _PGRow:
    """Wrapper unificado para sqlite3.Row e dict do psycopg2 com suporte a .get(), [], in, iter etc."""
    def __init__(self, d):
        if d is None:
            self._d = {}
        elif hasattr(d, 'keys'):
            try:
                self._d = {k: d[k] for k in d.keys()}
            except Exception:
                self._d = dict(d)
        elif isinstance(d, dict):
            self._d = dict(d)
        else:
            self._d = {}

    def __getitem__(self, key):
        if isinstance(key, int):
            vals = list(self._d.values())
            if 0 <= key < len(vals):
                return vals[key]
            return None
        return self._d.get(key)

    def __getattr__(self, key):
        try:
            return self._d[key]
        except KeyError:
            raise AttributeError(key)

    def __contains__(self, key):
        return key in self._d

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)

    def __bool__(self):
        return bool(self._d)

    def get(self, key, default=None):
        return self._d.get(key, default)

    def keys(self):
        return self._d.keys()

    def values(self):
        return self._d.values()

    def items(self):
        return self._d.items()


def _exec(conn, sql, params=None):
    """Executa uma query adaptando o SQL e retornando cursor."""
    cur = conn.cursor()
    adapted = _adapt_sql(sql)
    if params is not None and len(params) > 0:
        cur.execute(adapted, params)
    else:
        cur.execute(adapted)
    return cur


def _fetchone(conn, sql, params=None):
    """Executa SELECT e retorna a primeira linha como Row-like."""
    cur = _exec(conn, sql, params)
    row = cur.fetchone()
    if row is None:
        return None
    return _PGRow(row)


def _fetchall(conn, sql, params=None):
    """Executa SELECT e retorna todas as linhas como lista de Row-like."""
    cur = _exec(conn, sql, params)
    rows = cur.fetchall()
    return [_PGRow(r) for r in rows]


def _get_assistentes_sociais(conn):
    """Busca todas as assistentes sociais priorizando Rosicláudia de forma segura no SQLite e PostgreSQL."""
    p1 = '%rosiclaudia%'
    p2 = '%rosicláudia%'
    sql = f"""
        SELECT id, nome, unidade, perfil FROM usuarios
        WHERE perfil='assistente_social' OR LOWER(nome) LIKE {PH} OR LOWER(nome) LIKE {PH}
        ORDER BY CASE WHEN LOWER(nome) LIKE {PH} OR LOWER(nome) LIKE {PH} THEN 0 ELSE 1 END, nome ASC
    """
    return _fetchall(conn, sql, (p1, p2, p1, p2))


_LOGO_EXISTS_CACHE = {}
_LOGO_B64_CACHE = {}


def _logo_url(filename):
    """Retorna a URL da logo se o arquivo existir (com cache em memória para evitar I/O de disco a cada request)."""
    if filename not in _LOGO_EXISTS_CACHE:
        _LOGO_EXISTS_CACHE[filename] = os.path.exists(os.path.join(LOGOS_DIR, filename))
    if _LOGO_EXISTS_CACHE[filename]:
        return url_for('static', filename=f'logos/{filename}')
    return None


def _get_logo_b64_cached(filename):
    """Lê e codifica a logo em Base64 uma única vez na memória RAM."""
    if filename in _LOGO_B64_CACHE:
        return _LOGO_B64_CACHE[filename]
    path_f = os.path.join(LOGOS_DIR, filename)
    if os.path.exists(path_f):
        try:
            with open(path_f, 'rb') as f:
                b64 = base64.b64encode(f.read()).decode('utf-8')
                _LOGO_B64_CACHE[filename] = f"data:image/png;base64,{b64}"
                return _LOGO_B64_CACHE[filename]
        except Exception:
            pass
    _LOGO_B64_CACHE[filename] = None
    return None


import base64
import secrets as _secrets_csrf

@app.context_processor
def inject_logos():
    """Disponibiliza as logos e o token CSRF em todos os templates (otimizado com cache em RAM)."""
    logo_25_url = _logo_url('cadunico_25anos.png')
    logo_25_b64 = _get_logo_b64_cached('cadunico_25anos.png')
    logo_pref_b64 = _get_logo_b64_cached('prefeitura.png')

    csrf_tok = ''
    if 'usuario_id' in session:
        if not session.get('csrf_token'):
            session['csrf_token'] = _secrets_csrf.token_hex(16)
        csrf_tok = session['csrf_token']

    return dict(
        logo_prefeitura=_logo_url('prefeitura.png'),
        logo_prefeitura_b64=logo_pref_b64,
        logo_setas=_logo_url('setas.png'),
        logo_cadunico=logo_25_url or _logo_url('cadunico.png'),
        logo_cadunico_25_b64=logo_25_b64,
        logo_bolsafamilia=_logo_url('bolsafamilia.png'),
        bairros_list=get_bairros_por_usuario(session.get('unidade')),
        bairros_urbanos=get_bairros_por_usuario(session.get('unidade')),
        localidades_sugestao_extra=LOCALIDADES_SUGESTAO_DIGITACAO,
        motivos_visita=MOTIVOS_VISITA,
        csrf_token=csrf_tok,
    )

# ---------------------------------------------------------------------------
# Sistema de Armazenamento Persistente de Anexos (Banco de Dados + Cloudinary + Cache)
# ---------------------------------------------------------------------------
import os as _os
import base64 as _base64
import mimetypes as _mimetypes

_CLOUDINARY_URL = _os.environ.get('CLOUDINARY_URL', '')


def _comprimir_anexo_bytes(raw_bytes, filename_orig):
    """Comprime imagens e preserva integralmente arquivos PDF para evitar qualquer corrupção de assinaturas ou estruturas."""
    if not raw_bytes:
        return raw_bytes

    ext = filename_orig.rsplit('.', 1)[-1].lower() if '.' in filename_orig else ''

    # 1. Arquivos PDF: preserva 100% dos bytes originais para integridade máxima (assinaturas, carimbos e páginas)
    if ext == 'pdf':
        return raw_bytes

    # 2. Compressao de Imagens via PIL / Pillow
    elif ext in ('jpg', 'jpeg', 'png', 'webp'):
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(raw_bytes))

            if ext in ('jpg', 'jpeg') and img.mode in ('RGBA', 'P', 'LA'):
                img = img.convert('RGB')

            # Redimensiona se for maior que 1920px (preserva qualidade HD e reduz tamanho)
            img.thumbnail((1920, 1920), Image.Resampling.LANCZOS)

            out = io.BytesIO()
            if ext in ('jpg', 'jpeg'):
                img.save(out, format='JPEG', quality=75, optimize=True)
            elif ext == 'png':
                img.save(out, format='PNG', optimize=True)
            elif ext == 'webp':
                img.save(out, format='WEBP', quality=75, optimize=True)
            else:
                img.save(out, format=img.format or 'JPEG', quality=75, optimize=True)

            compressed_bytes = out.getvalue()
            if compressed_bytes and len(compressed_bytes) < len(raw_bytes):
                app.logger.info(f"Imagem comprimida: {len(raw_bytes)} B -> {len(compressed_bytes)} B")
                return compressed_bytes
        except Exception as ex_img:
            app.logger.warning(f"Não foi possível comprimir imagem ({filename_orig}): {ex_img}")

    return raw_bytes


def _salvar_arquivo_no_banco(caminho_relativo, nome_orig, file_bytes, mime_type='application/octet-stream'):
    """Salva os bytes do arquivo em base64 na tabela arquivos_anexos para persistência definitiva no Supabase/PostgreSQL/SQLite."""
    if not file_bytes:
        return
    try:
        b64_str = _base64.b64encode(file_bytes).decode('ascii')
        agora = datetime.now(_TZ_BELEM).isoformat()
        conn = get_db()
        if _is_pg():
            _exec(conn, """
                INSERT INTO arquivos_anexos (caminho_relativo, nome_arquivo, mime_type, conteudo_base64, tamanho_bytes, criado_em)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (caminho_relativo) DO UPDATE SET
                    conteudo_base64 = EXCLUDED.conteudo_base64,
                    tamanho_bytes = EXCLUDED.tamanho_bytes,
                    criado_em = EXCLUDED.criado_em
            """, (caminho_relativo, nome_orig, mime_type, b64_str, len(file_bytes), agora))
        else:
            _exec(conn, """
                INSERT OR REPLACE INTO arquivos_anexos (caminho_relativo, nome_arquivo, mime_type, conteudo_base64, tamanho_bytes, criado_em)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (caminho_relativo, nome_orig, mime_type, b64_str, len(file_bytes), agora))
        conn.commit()
        conn.close()
    except Exception as e:
        app.logger.error(f"Erro ao salvar arquivo em arquivos_anexos: {e}")


def _upload_anexo(file_obj, pasta='visitas'):
    """Salva o anexo com armazenamento permanente e seguro.
    PDFs e documentos são SEMPRE armazenados no banco de dados (Supabase PostgreSQL) e servidos internamente
    para evitar restrições de 401 Unauthorized do Cloudinary."""
    if not file_obj or not hasattr(file_obj, 'filename') or not file_obj.filename:
        return None, None

    filename_orig = file_obj.filename.strip()
    if not filename_orig:
        return None, None

    try:
        file_obj.seek(0)
        if hasattr(file_obj, 'read'):
            raw_bytes = file_obj.read()
        else:
            raw_bytes = file_obj.getvalue()
    except Exception:
        return None, None

    if not raw_bytes:
        return None, None

    # Aplica compressao em imagens e preserva integridade exata de PDFs
    final_bytes = _comprimir_anexo_bytes(raw_bytes, filename_orig)

    # Identifica MIME Type
    ext = filename_orig.rsplit('.', 1)[-1].lower() if '.' in filename_orig else ''
    mime_map = {
        'pdf': 'application/pdf',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'png': 'image/png',
        'webp': 'image/webp',
        'heic': 'image/heic',
        'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    }
    mime_type = mime_map.get(ext, 'application/octet-stream')

    # 1. Se for IMAGEM e Cloudinary estiver configurado, pode usar Cloudinary
    if ext in ('jpg', 'jpeg', 'png', 'webp', 'heic') and (_CLOUDINARY_URL or (
        _os.environ.get('CLOUDINARY_CLOUD_NAME') and
        _os.environ.get('CLOUDINARY_API_KEY') and
        _os.environ.get('CLOUDINARY_API_SECRET')
    )):
        try:
            import cloudinary
            import cloudinary.uploader
            cloudinary.config(
                cloud_name=_os.environ.get('CLOUDINARY_CLOUD_NAME', ''),
                api_key=_os.environ.get('CLOUDINARY_API_KEY', ''),
                api_secret=_os.environ.get('CLOUDINARY_API_SECRET', ''),
            )
            file_stream = io.BytesIO(final_bytes)
            file_stream.filename = filename_orig
            result = cloudinary.uploader.upload(
                file_stream,
                folder=pasta,
                resource_type='image',
            )
            cld_url = result.get('secure_url') or result.get('url')
            if cld_url:
                _salvar_arquivo_no_banco(cld_url, filename_orig, final_bytes, mime_type)
                return cld_url, filename_orig
        except Exception as e:
            app.logger.error(f'Cloudinary upload error: {e}')

    # 2. ARMAZENAMENTO PERSISTENTE NO BANCO DE DADOS (Supabase PostgreSQL / SQLite)
    # PDFs e documentos são SEMPRE salvos internamente para garantir 100% de disponibilidade sem bloqueio 401 do Cloudinary
    try:
        import uuid
        from werkzeug.utils import secure_filename

        raw_base = filename_orig.rsplit('.', 1)[0] if '.' in filename_orig else filename_orig
        safe_base = secure_filename(raw_base) or 'anexo'
        ext_dot = f".{ext}" if ext else ""
        unique_name = f"{uuid.uuid4().hex[:10]}_{safe_base}{ext_dot}"

        relative_url = f'/static/uploads/{pasta}/{unique_name}'

        # A. Salva no banco de dados (Supabase PostgreSQL / SQLite) - NUNCA SE PERDE E NUNCA DÁ 401!
        _salvar_arquivo_no_banco(relative_url, filename_orig, final_bytes, mime_type)

        # B. Salva no disco local para carregamento veloz em cache
        upload_dir = os.path.join(app.root_path, 'static', 'uploads', pasta)
        os.makedirs(upload_dir, exist_ok=True)
        dest_path = os.path.join(upload_dir, unique_name)
        with open(dest_path, 'wb') as f_out:
            f_out.write(final_bytes)

        return relative_url, filename_orig
    except Exception as ex_local:
        app.logger.error(f'Erro ao salvar anexo internamente: {ex_local}')
        return None, None




def _garantir_pdf_valido(file_bytes, nome_arquivo="documento.pdf"):
    """Garante que os bytes retornados sejam uma estrutura PDF 100% válida e legível pelo navegador."""
    if not file_bytes:
        return file_bytes
    if file_bytes.startswith(b'%PDF'):
        return file_bytes
    
    # Se for texto antigo ou dummy de teste, encapsula em um documento PDF formal
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        from reportlab.lib import colors
        
        texto_original = file_bytes.decode('utf-8', errors='ignore') if file_bytes else 'Documento Anexo'
        buf = io.BytesIO()
        p = canvas.Canvas(buf, pagesize=A4)
        width, height = A4
        
        # Topo
        p.setFillColor(colors.HexColor("#00542A"))
        p.rect(0, height - 60, width, 60, fill=1, stroke=0)
        p.setFillColor(colors.white)
        p.setFont("Helvetica-Bold", 14)
        p.drawString(40, height - 38, "SISTEMA CADASTRO ÚNICO — TOMÉ-AÇU / PA")
        
        # Título
        p.setFillColor(colors.HexColor("#1E293B"))
        p.setFont("Helvetica-Bold", 12)
        p.drawString(40, height - 100, f"Documento Anexo: {nome_arquivo}")
        
        # Informações
        p.setFont("Helvetica", 10)
        p.drawString(40, height - 130, f"Conteúdo do Registro: {texto_original}")
        
        # Rodapé
        p.setFillColor(colors.HexColor("#64748B"))
        p.setFont("Helvetica-Oblique", 8)
        p.drawString(40, 40, "Documento emitido/armazenado pelo Sistema Oficial do Cadastro Único & SETAS.")
        
        p.showPage()
        p.save()
        buf.seek(0)
        return buf.getvalue()
    except Exception:
        return file_bytes


@app.route('/static/uploads/<path:filename>')
@app.route('/uploads/<path:filename>')
@app.route('/anexo/download/<path:filename>')
@app.route('/anexo/view/<path:filename>')
def servir_arquivo_anexo(filename):
    """Serve arquivos de upload com autenticação obrigatória e restauração automática do banco."""
    if _requer_login():
        return redirect(url_for('login'))

    local_path = os.path.join(app.root_path, 'static', 'uploads', filename)
    nome_simples = filename.split('/')[-1].split('\\')[-1]
    ext = nome_simples.rsplit('.', 1)[-1].lower() if '.' in nome_simples else ''
    mime_padrao = 'application/pdf' if ext == 'pdf' else (_mimetypes.guess_type(nome_simples)[0] or 'application/octet-stream')

    # 1. Se já existe no disco local
    if os.path.isfile(local_path):
        try:
            with open(local_path, 'rb') as f_in:
                raw_disk = f_in.read()
            if ext == 'pdf':
                raw_disk = _garantir_pdf_valido(raw_disk, nome_simples)
            resp = send_file(io.BytesIO(raw_disk), mimetype=mime_padrao, as_attachment=False, download_name=nome_simples)
            resp.headers['Content-Disposition'] = f'inline; filename="{nome_simples}"'
            resp.headers['X-Content-Type-Options'] = 'nosniff'
            return resp
        except Exception:
            pass

    # 2. Se não existir no disco (servidor reiniciou), restaura do banco de dados
    rel_busca = f"/static/uploads/{filename.replace('\\', '/')}"
    caminho_like = f"%{nome_simples}%"
    
    conn = get_db()
    row = _fetchone(conn, """
        SELECT nome_arquivo, mime_type, conteudo_base64
        FROM arquivos_anexos
        WHERE caminho_relativo = ? OR caminho_relativo LIKE ?
        ORDER BY id DESC LIMIT 1
    """, (rel_busca, caminho_like))
    conn.close()

    if row and row['conteudo_base64']:
        try:
            file_bytes = _base64.b64decode(row['conteudo_base64'])
            if ext == 'pdf':
                file_bytes = _garantir_pdf_valido(file_bytes, row['nome_arquivo'])

            # Recria o arquivo no disco para cache futuro
            try:
                os.makedirs(os.path.dirname(local_path), exist_ok=True)
                with open(local_path, 'wb') as f_out:
                    f_out.write(file_bytes)
            except Exception:
                pass

            mime = row['mime_type'] or mime_padrao
            resp = send_file(
                io.BytesIO(file_bytes),
                mimetype=mime,
                as_attachment=False,
                download_name=row['nome_arquivo']
            )
            resp.headers['Content-Disposition'] = f'inline; filename="{row["nome_arquivo"]}"'
            resp.headers['X-Content-Type-Options'] = 'nosniff'
            return resp
        except Exception as e:
            app.logger.error(f"Erro ao decodificar anexo do banco: {e}")

    # 3. Se for URL externa (Cloudinary), redireciona
    if filename.startswith('http://') or filename.startswith('https://'):
        return redirect(filename)

    flash('Arquivo anexo não localizado.', 'aviso')
    return redirect(url_for('painel_visitas'))



TIPOS_ATENDIMENTO = [
    "Atendimento Social (Escuta)",
    "Bloqueio de Benefício",
    "Desbloqueio de Benefício",
    "CadÚnico para BPC - 1ª Vez (Idoso)",
    "CadÚnico para BPC - 1ª Vez (PCD)",
    "CadÚnico para BPC - Atualização (Idoso)",
    "CadÚnico para BPC - Atualização (PCD)",
    "Carteira do Idoso Emitida",
    "Comprovante de Cadastro",
    "Consulta Cadastro Único",
    "Consulta SIBEC",
    "Encaminhamento",
    "Exclusão de membros",
    "Folha de Pagamento (SIBEC)",
    "Inclusão de membros",
    "Inscrição do CadÚnico",
    "Recadastramento",
    "Reversão de Cancelamento",
    "Transferência de Município",
    "Tarifa Social de Energia Elétrica",
    "CadÚnico Unipessoal",
    "Visita Domiciliar",
    "Troca de RF",
]

TIPOS_ASSISTENTE_SOCIAL = {
    "Atendimento Social (Escuta)",
    "Visita Domiciliar",
    "Encaminhamento",
}

TIPOS_SIBEC = {
    "Bloqueio de Benefício",
    "Desbloqueio de Benefício",
    "Consulta SIBEC",
    "Folha de Pagamento (SIBEC)",
    "Reversão de Cancelamento",
}
ORIGENS = ["Demanda Espontânea", "Encaminhado", "Visita Domiciliar"]

MOTIVOS_VISITA = [
    "Família Unipessoal (Averiguação obrigatória de cadastros unipessoais)",
    "Averiguação Cadastral",
    "Revisão Cadastral",
    "Busca Ativa",
    "Denúncia",
    "Suspeita de Inconsistência Cadastral",
    "Verificação de Endereço",
    "Verificação da Composição Familiar",
    "Exclusão de Membros da Família",
    "Inclusão Cadastral Domiciliar",
    "Atualização Cadastral Domiciliar",
    "Pessoa Idosa com dificuldade de locomoção",
    "Pessoa com Deficiência",
    "Pessoa Acamada",
    "Encaminhamento do CRAS",
    "Encaminhamento do CREAS",
    "Solicitação da Gestão do Cadastro Único",
    "Solicitação da Secretaria de Assistência Social (SETAS)",
    "Solicitação do Ministério Público",
    "Solicitação do Poder Judiciário",
    "Outro",
]

ORGAOS_ENCAMINHADORES = [
    "Demanda Espontânea (sem encaminhamento)",
    "CRAS",
    "CREAS",
    "SETAS",
    "SEMED",
    "SEMSA",
    "Conselho Tutelar – Sede",
    "Conselho Tutelar – 4 Bocas",
    "Ministério Público",
    "Defensoria Pública",
    "Poder Judiciário",
    "Equatorial Pará",
    "Outro",
]

MOTIVOS_ENCAMINHAMENTO = [
    "Inclusão no Cadastro Único",
    "Atualização Cadastral",
    "Averiguação Cadastral",
    "Revisão Cadastral",
    "Emissão de NIS",
    "Cadastro para BPC",
    "Programa Bolsa Família",
    "Tarifa Social de Energia",
    "Visita Domiciliar",
    "Busca Ativa",
    "Orientação",
    "Outro",
]

SITUACES_ENCAMINHAMENTO = ["Atendido", "Pendente", "Cancelado", "Não localizado"]

BAIRROS_QUATRO_BOCAS = [
    "Alveslandia",
    "Alvorada",
    "Alvoradinha",
    "Bairro Novo",
    "Centro (QB)",
    "Cidina",
    "Conquista",
    "Nobre",
    "Novo Horizonte",
    "Residencial Ipitinga",
    "Serraria",
    "Torre",
    "Tsuruzaki",
    "Tucano I",
    "Tucano II",
    "Venceslau",
    "Vitória",
]

BAIRROS_TOME_ACU_SEDE = [
    "Campina",
    "Centro (Sede)",
    "Constran",
    "Fátima",
    "Kanebo",
    "Maranhense",
    "Pedreira",
    "Portelinha",
    "Tabom",
]

BAIRROS_URBANOS = BAIRROS_TOME_ACU_SEDE + BAIRROS_QUATRO_BOCAS
BAIRROS_TOME_ACU = BAIRROS_URBANOS

# Localidades extras (Novos Residenciais, Vilas, Colônias, Ramais, Assentamentos, Quilombos e Aldeias)
# Não aparecem na lista suspensa fixa quando o campo está vazio, mas são sugeridas automaticamente ao digitar.
LOCALIDADES_SUGESTAO_DIGITACAO = [
    # Novos Residenciais, Loteamentos e Expansões Urbanas
    {"nome": "Residencial Vale do Ipitinga", "cat": "Residencial / Expansão Urbana"},
    {"nome": "Residencial Nova Esperança", "cat": "Residencial / Expansão Urbana"},
    {"nome": "Residencial Raízes", "cat": "Residencial / Expansão Urbana"},
    {"nome": "Loteamento do Abreu", "cat": "Loteamento / Expansão Urbana"},
    {"nome": "Nova Esperança", "cat": "Bairro / Expansão Urbana"},
    {"nome": "Nova Vida", "cat": "Bairro / Expansão Urbana"},
    {"nome": "Parmalat", "cat": "Bairro / Expansão Urbana"},
    {"nome": "Portelinha II", "cat": "Expansão Urbana"},
    {"nome": "Portelinha III", "cat": "Expansão Urbana"},
    {"nome": "Cidina II", "cat": "Expansão Urbana"},
    {"nome": "Novo Horizonte II", "cat": "Expansão Urbana"},
    # Vilas e Colônias Rurais
    {"nome": "Vila Forquilha", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Socorro", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Nova", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Água Branca", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Urucuré", "cat": "Vila — Zona Rural"},
    {"nome": "Vila do Breu", "cat": "Vila — Zona Rural"},
    {"nome": "Colônia Jamic", "cat": "Colônia — Zona Rural"},
    {"nome": "Curva da Jamic", "cat": "Localidade — Zona Rural"},
    {"nome": "Colônia do Areial", "cat": "Colônia — Zona Rural"},
    {"nome": "Vila Água Azul", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Sempre Alegre", "cat": "Vila — Zona Rural"},
    {"nome": "Vila São João", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Manoel Geraldo", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Betel", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Nova Betel", "cat": "Vila — Zona Rural"},
    {"nome": "Nova Olinda", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Canindé", "cat": "Vila — Zona Rural"},
    {"nome": "Vila São Raimundo", "cat": "Vila — Zona Rural"},
    {"nome": "Vila do Riba", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Apuí", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Chibé", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Santo Antônio", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Pela Fé", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Picareta", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Santa Cruz", "cat": "Vila — Zona Rural"},
    {"nome": "Vila da União", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Cristal", "cat": "Vila — Zona Rural"},
    {"nome": "Vila Casa de Tábua", "cat": "Vila — Zona Rural"},
    {"nome": "Tropicália", "cat": "Vila / Comunidade — Zona Rural"},
    # Ramais, Vicinais e Rodovias
    {"nome": "Ramal do Ubim", "cat": "Ramal — Zona Rural"},
    {"nome": "Ubim", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal da Arraia", "cat": "Ramal — Zona Rural"},
    {"nome": "Arraia", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal Mariquita", "cat": "Ramal — Zona Rural"},
    {"nome": "Mariquita Rosário", "cat": "Comunidade — Zona Rural"},
    {"nome": "Mariquita São Marcos", "cat": "Comunidade — Zona Rural"},
    {"nome": "Mariquita São Paulo", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal Santa Rosa", "cat": "Ramal — Zona Rural"},
    {"nome": "Comunidade Santa Rosa", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal Vila Socorro", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Ipitinga", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Vila São João", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Sempre Alegre", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Manoel Geraldo", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Castanhalzinho", "cat": "Ramal — Zona Rural"},
    {"nome": "Castanhalzinho", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal Cuxiú", "cat": "Ramal — Zona Rural"},
    {"nome": "Alto Cuxiú", "cat": "Comunidade — Zona Rural"},
    {"nome": "Baixo Cuxiú", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal Binteua", "cat": "Ramal — Zona Rural"},
    {"nome": "Binteua", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal São Raimundo", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Ipiranga", "cat": "Ramal — Zona Rural"},
    {"nome": "Ipiranguinha", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal Roda D'Água", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Picareta", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Marupaúba", "cat": "Ramal — Zona Rural"},
    {"nome": "Marupaúba", "cat": "Comunidade — Zona Rural"},
    {"nome": "Marupaúba Beira Rio", "cat": "Comunidade Ribeirinha — Zona Rural"},
    {"nome": "Ramal Itabocal", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Bitolão", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Açaiteua", "cat": "Ramal — Zona Rural"},
    {"nome": "Açaiteua", "cat": "Comunidade — Zona Rural"},
    {"nome": "Ramal Tiririca", "cat": "Ramal — Zona Rural"},
    {"nome": "Ramal Bom Jesus", "cat": "Ramal — Zona Rural"},
    {"nome": "Vicinal dos Amigos", "cat": "Vicinal — Zona Rural"},
    {"nome": "Trinta Lotes", "cat": "Localidade — Zona Rural"},
    {"nome": "Turé I", "cat": "Polo Turé — Zona Rural"},
    {"nome": "Turé II", "cat": "Polo Turé — Zona Rural"},
    {"nome": "Turé III", "cat": "Polo Turé — Zona Rural"},
    {"nome": "Rodovia PA-140", "cat": "Eixo Rodoviário — Zona Rural"},
    {"nome": "Rodovia PA-256", "cat": "Eixo Rodoviário — Zona Rural"},
    # Assentamentos e Comunidades Rurais / Ribeirinhas
    {"nome": "Assentamento Estrela", "cat": "PA / Assentamento Rural"},
    {"nome": "Assentamento Pela Fé", "cat": "PA / Assentamento Rural"},
    {"nome": "Assentamento União", "cat": "PA / Assentamento Rural"},
    {"nome": "Assentamento Miritipitanga", "cat": "PA / Assentamento Rural"},
    {"nome": "Comunidade Mancha Negra", "cat": "Comunidade — Zona Rural"},
    {"nome": "Massaranduba", "cat": "Comunidade — Zona Rural"},
    {"nome": "Comunidade Livramento", "cat": "Comunidade — Zona Rural"},
    {"nome": "Comunidade Fé em Deus", "cat": "Comunidade — Zona Rural"},
    {"nome": "Comunidade São Cristóvão", "cat": "Comunidade — Zona Rural"},
    {"nome": "Comunidade Santa Clara", "cat": "Comunidade — Zona Rural"},
    {"nome": "Comunidade Bom Sossego", "cat": "Comunidade — Zona Rural"},
    {"nome": "Comunidade Nova Regeneração", "cat": "Comunidade — Zona Rural"},
    {"nome": "Igapó-Açu", "cat": "Comunidade — Zona Rural"},
    {"nome": "Igarapé Tomé-Açu", "cat": "Comunidade Ribeirinha"},
    {"nome": "Parauá", "cat": "Comunidade — Zona Rural"},
    {"nome": "Bacuriteua", "cat": "Comunidade — Zona Rural"},
    {"nome": "Calmaria", "cat": "Comunidade — Zona Rural"},
    {"nome": "Rio Pequeno", "cat": "Comunidade — Zona Rural"},
    {"nome": "Curimã", "cat": "Comunidade — Zona Rural"},
    {"nome": "Anoerazinho", "cat": "Comunidade — Zona Rural"},
    # Comunidades Quilombolas e Terras Indígenas
    {"nome": "Comunidade Quilombola Itabocal Ponte", "cat": "Território Quilombola"},
    {"nome": "Comunidade Quilombola Forte do Castelo", "cat": "Território Quilombola"},
    {"nome": "Comunidade Quilombola Rosa de Saron", "cat": "Território Quilombola"},
    {"nome": "Comunidade Quilombola São Pedro", "cat": "Território Quilombola"},
    {"nome": "Comunidade Quilombola Tucumandeua", "cat": "Território Quilombola"},
    {"nome": "Comunidade Quilombola Nova Betel", "cat": "Território Quilombola"},
    {"nome": "Aldeia Acará-Mirim", "cat": "Terra Indígena Tembé"},
    {"nome": "Aldeia Kunawarú", "cat": "Terra Indígena Tembé"},
    {"nome": "Aldeia Cuxiú-Mirim", "cat": "Terra Indígena Tembé"},
    {"nome": "Aldeia Arumateua", "cat": "Terra Indígena Tembé"},
]


def get_bairros_por_usuario(unidade_usuario=None):
    """Retorna lista de bairros priorizando a unidade/polo do entrevistador em ordem alfabética."""
    u_norm = (unidade_usuario or '').lower()
    if 'quatro bocas' in u_norm or 'qb' in u_norm or '4 bocas' in u_norm:
        return BAIRROS_QUATRO_BOCAS + BAIRROS_TOME_ACU_SEDE
    else:
        return BAIRROS_TOME_ACU_SEDE + BAIRROS_QUATRO_BOCAS


# ---------------------------------------------------------------------------
# Validação de CPF
# ---------------------------------------------------------------------------

def validar_cpf(cpf: str) -> bool:
    """Valida CPF pelos dígitos verificadores. Aceita somente dígitos."""
    cpf = ''.join(c for c in cpf if c.isdigit())
    if len(cpf) != 11 or len(set(cpf)) == 1:
        return False
    for pos in range(9, 11):
        soma = sum(int(cpf[i]) * (pos + 1 - i) for i in range(pos))
        digito = (soma * 10 % 11) % 10
        if digito != int(cpf[pos]):
            return False
    return True

# ---------------------------------------------------------------------------
# Banco de dados
# ---------------------------------------------------------------------------


def _config_defaults() -> dict:
    """Valores padrão das configurações editáveis do relatório."""
    return {
        'coordenadora': 'Rosiane Rodrigues Shiozaki',
        'setor_nome': 'Setor do Cadastro Único /PBF',
        'endereco': 'Bairro: Campina - Rua Bruno de Menezes s/n',
        'email_setor': 'setascadastrounico@gmail.com',
        'email_admin_notificacao': 'setascadastrounico@gmail.com',
        'smtp_host': 'smtp.gmail.com',
        'smtp_port': '587',
        'smtp_user': 'setascadastrounico@gmail.com',
        'smtp_pass': '',
        'territorio': 'Sede do Município e Distrito de Quatro Bocas',
        'texto_identificacao': (
            'Ao dia três de janeiro de 2024 (03.01.2024), iniciamos o ano letivo com realização de serviços '
            'internos elaboração de planejamentos das atividades, para que possamos ofertar um atendimento '
            'humanizado e de qualidade aos usuários do Sistema Único da Assistência Social - SUAS, no setor '
            'do Cadastro Único no Centro de Atendimento ao Cidadão - CAC em Tomé-Açu, no CRAS em Q. Bocas. '
            'O cronograma proposto consiste em incentivar as equipes das Unidades de Saúde Educação a '
            'realizarem parcerias "in loco", para que junto aos equipamentos sociais disponíveis, os '
            'profissionais possam desempenhar uma atividade intensiva de divulgação e esclarecimentos '
            'junto à comunidade.'
        ),
        'texto_apresentacao': (
            'A equipe do Cadastro Único é composta por sete (07) entrevistadores e dois (02) digitadores. '
            'No SIBEC Sistema de Benefício ao Cidadão, existe um Operador Comum treinado para operar esse '
            'sistema, o qual é gerenciado por um Usuário Master capacitado pela Caixa Econômica Federal '
            'para fazer a administração de Benefícios das famílias beneficiárias do Programa Bolsa Família '
            'no Município.\n\n'
            'Porém ao término de cada mês esse Departamento do Cadastro Único/PBF registra em planilha '
            'diárias todos os atendimentos realizados para serem inseridos no Sistema Mensal de Atendimentos '
            '(RMA), junto à equipe técnica do CRAS, com o objetivo de depurar os dados do Cad. Único para '
            'a qualidade dessas informações e melhoria do Cadastro Único e Programa Bolsa Família no Município.'
        ),
        'rodape': 'End: R. Pres. Costa e Silva - 68682-000 – Quatro Bocas - Tomé-Açu/PA\nFone: (91) 99254-0128 / Email: setascadastrounico@gmail.com',
        'municipio': 'Tomé-Açu',
        'prazo_visita_padrao': '15',
        'prazo_visita_Averiguacao Cadastral': '15',
        'prazo_visita_Revisao Cadastral': '20',
        'prazo_visita_BPC': '30',
        'prazo_visita_Denuncia': '7',
        'prazo_visita_Atualizacao Cadastral': '15',
        'prazo_visita_Inclusao Cadastral': '15',
        'visita_titulo_doc': 'SOLICITAÇÃO DE VISITA DOMICILIAR',
        'visita_subtitulo_doc': 'Secretaria Municipal de Trabalho e Assistência Social - Setor do Cadastro Único / PBF',
        'visita_orientacao_texto': (
            'A visita domiciliar é uma ação de acompanhamento cadastral e socioassistencial. '
            'O entrevistador/assistente social deve averiguar as informações declaradas, registrando o parecer '
            'técnico e garantindo a qualidade dos dados do Cadastro Único.'
        ),
        'visita_assinatura_1': 'Assinatura do Entrevistador / Assistente Social',
        'visita_assinatura_2': 'Assinatura do Responsável Familiar (RF)',
        'visita_rodape_txt': 'Setor do Cadastro Único e Programa Bolsa Família',
        'telegram_bot_token': '',
        'telegram_chat_id': '',
        'telegram_backup_ativo': '0',
        'telegram_backup_frequencia': '1h',
        'telegram_ultimo_backup': '',
        # Troca obrigatória de senha para todos: instante (ISO, Belém) a partir do
        # qual só vale senha alterada depois dele. '' = exigência desligada.
        'troca_senha_obrigatoria_desde': '',
    }


_CONFIG_CACHE = {'data': None, 'ts': 0.0}


def get_config() -> dict:
    """Retorna todas as configurações do relatório do banco (com cache em memória de 25s para reduzir TTFB)."""
    import time as _t
    agora_ts = _t.time()
    if _CONFIG_CACHE['data'] is not None and (agora_ts - _CONFIG_CACHE['ts']) < 25.0:
        return dict(_CONFIG_CACHE['data'])
    conn = get_db()
    rows = _fetchall(conn, "SELECT chave, valor FROM config_relatorio")
    conn.close()
    cfg = _config_defaults()
    for row in rows:
        cfg[row['chave']] = row['valor']
    _CONFIG_CACHE['data'] = dict(cfg)
    _CONFIG_CACHE['ts'] = agora_ts
    return cfg


def set_config(chave: str, valor: str):
    """Atualiza ou insere uma configuração e invalida o cache em memória."""
    conn = get_db()
    if _USE_PG:
        _exec(conn,
            "INSERT INTO config_relatorio (chave, valor) VALUES (%s, %s) ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor",
            (chave, valor)
        )
    else:
        _exec(conn,
            "INSERT OR REPLACE INTO config_relatorio (chave, valor) VALUES (?, ?)",
            (chave, valor)
        )
    conn.commit()
    conn.close()
    _CONFIG_CACHE['data'] = None
    _CONFIG_CACHE['ts'] = 0.0


def _processar_sla_visitas(visitas, cfg=None):
    """
    Calcula dias decorridos, prazo limite (SLA) e sinaliza se a solicitação está em atraso.
    """
    if cfg is None:
        cfg = get_config()
    hoje = date.today()
    atrasadas_count = 0
    visitas_processadas = []

    for v in visitas:
        v_dict = dict(v) if not isinstance(v, dict) else dict(v)
        motivo = v_dict.get('motivo') or 'Padrão'
        
        # Buscar prazo específico do motivo ou prazo padrão
        prazo_key = f"prazo_visita_{motivo}"
        prazo_str = cfg.get(prazo_key, cfg.get('prazo_visita_padrao', '15'))
        try:
            prazo_dias = int(prazo_str)
        except (ValueError, TypeError):
            prazo_dias = 15

        criado_str = str(v_dict.get('criado_em', ''))[:10]
        try:
            dt_criado = datetime.strptime(criado_str, '%Y-%m-%d').date()
            dias_decorridos = (hoje - dt_criado).days
        except Exception:
            dias_decorridos = 0

        atrasada = (v_dict.get('status') in ('Pendente', 'encaminhada_social')) and (dias_decorridos > prazo_dias)
        dias_atraso = (dias_decorridos - prazo_dias) if atrasada else 0

        if atrasada:
            atrasadas_count += 1

        v_dict['dias_decorridos'] = dias_decorridos
        v_dict['prazo_dias'] = prazo_dias
        v_dict['atrasada'] = atrasada
        v_dict['dias_atraso'] = dias_atraso
        visitas_processadas.append(v_dict)

    return visitas_processadas, atrasadas_count


# ---------------------------------------------------------------------------
# Validação de arquivos — fotos e parecer AS
# ---------------------------------------------------------------------------

_EXTENSOES_FOTO     = {'.jpg', '.jpeg', '.png', '.webp'}
_EXTENSAO_PARECER   = '.pdf'
_TAMANHO_MAX_FOTO   = 10 * 1024 * 1024   # 10 MB
_TAMANHO_MAX_PARECER = 20 * 1024 * 1024  # 20 MB


def _extensao(filename: str) -> str:
    return os.path.splitext(filename)[1].lower()


def _validar_foto(arquivo) -> str | None:
    ext = _extensao(arquivo.filename)
    if ext not in _EXTENSOES_FOTO:
        return f"Formato não suportado: '{arquivo.filename}'. Use JPG, PNG ou WEBP."
    arquivo.seek(0, 2)
    tamanho = arquivo.tell()
    arquivo.seek(0)
    if tamanho > _TAMANHO_MAX_FOTO:
        return f"A imagem '{arquivo.filename}' excede o limite de 10 MB."
    return None


def _validar_parecer(arquivo) -> str | None:
    if _extensao(arquivo.filename) != _EXTENSAO_PARECER:
        return "O parecer deve ser um arquivo PDF."
    arquivo.seek(0, 2)
    tamanho = arquivo.tell()
    arquivo.seek(0)
    if tamanho > _TAMANHO_MAX_PARECER:
        return "O arquivo PDF excede o limite de 20 MB."
    return None


# ---------------------------------------------------------------------------
# Geração de PDF — solicitação de visita
# ---------------------------------------------------------------------------

def _logo_path(filename: str):
    """Retorna o caminho absoluto da logo se existir, senão None."""
    path = os.path.join(BASE_DIR, 'static', 'logos', filename)
    return path if os.path.exists(path) else None


def _build_pdf_story(visita, solicitante, responsavel, cfg: dict) -> list:
    if isinstance(visita, (sqlite3.Row, dict)):
        visita = dict(visita)
    if isinstance(solicitante, (sqlite3.Row, dict)):
        solicitante = dict(solicitante)
    if isinstance(responsavel, (sqlite3.Row, dict)):
        responsavel = dict(responsavel)

    styles = getSampleStyleSheet()
    verde_escuro = rl_colors.HexColor('#00542A')
    verde_vibrante = rl_colors.HexColor('#00883A')
    roxo = rl_colors.HexColor('#783DB2')
    cinza_fundo = rl_colors.HexColor('#F8F9FA')
    verde_claro = rl_colors.HexColor('#F0FDF4')
    cinza_t = rl_colors.HexColor('#4B5563')
    branco = rl_colors.white

    def par(text, size=10, bold=False, color=rl_colors.black, align='LEFT'):
        from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT, TA_JUSTIFY
        al = {'LEFT': TA_LEFT, 'CENTER': TA_CENTER, 'RIGHT': TA_RIGHT, 'JUSTIFY': TA_JUSTIFY}.get(align, TA_LEFT)
        st = ParagraphStyle('x', fontSize=size, fontName='Helvetica-Bold' if bold else 'Helvetica',
                            textColor=color, alignment=al, leading=size * 1.3)
        return Paragraph(str(text or ''), st)

    story = []

    # ── Timbrado / Cabeçalho de Imagem Oficial ────────────────────────────────
    img_hdr_path = os.path.join(app.root_path, 'static', 'report_assets', 'image3.png')
    if not os.path.exists(img_hdr_path):
        img_hdr_path = os.path.join(BASE_DIR, 'static', 'report_assets', 'image3.png')
    
    if os.path.exists(img_hdr_path):
        try:
            story.append(RLImage(img_hdr_path, width=17*cm, height=2.8*cm))
            story.append(Spacer(1, 0.3*cm))
        except Exception:
            pass

    # ── Título do Documento (Configurável pelo Admin) ─────────────────────────
    titulo_doc = cfg.get('visita_titulo_doc', 'SOLICITAÇÃO DE VISITA DOMICILIAR').upper()
    subtitulo_doc = cfg.get('visita_subtitulo_doc', 'Secretaria Municipal de Trabalho e Assistência Social - Setor do Cadastro Único / PBF')

    titulo_tbl = Table([
        [par(titulo_doc, size=12, bold=True, color=verde_escuro, align='CENTER')],
        [par(subtitulo_doc, size=9, bold=True, color=cinza_t, align='CENTER')],
    ], colWidths=[17*cm])
    story.append(titulo_tbl)
    story.append(Spacer(1, 0.4*cm))

    # ── Barra Número VD e Status Oficial ─────────────────────────────────────
    numero_vd = visita.get('numero_vd') or f"#{visita['id']}"
    status    = visita.get('status', 'Pendente')

    barra = Table([[
        par(f'Nº DA SOLICITAÇÃO: {numero_vd}', size=11, bold=True, color=branco),
        par(f'STATUS: {status.upper()}', size=11, bold=True, color=branco, align='RIGHT')
    ]], colWidths=[10*cm, 7*cm])
    barra.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), verde_escuro),
        ('TOPPADDING',  (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING',  (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
    ]))
    story.append(barra)
    story.append(Spacer(1, 0.4*cm))

    # ── Banner Secção 1: Dados do Beneficiário ──────────────────────────────
    hdr_sec1 = Table([[par('1. DADOS DA FAMÍLIA E LOCALIZAÇÃO', size=10, bold=True, color=branco, align='CENTER')]], colWidths=[17*cm])
    hdr_sec1.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), verde_escuro),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(hdr_sec1)

    end_parts = []
    for p in [visita.get('logradouro'), visita.get('numero'), visita.get('complemento')]:
        if p: end_parts.append(p)
    endereco = ', '.join(end_parts) if end_parts else '—'

    tels = ' / '.join(filter(None, [visita.get('telefone1'), visita.get('telefone2')])) or '—'

    dados = [
        [par('CPF DO RESPONSÁVEL FAMILIAR (RF)', size=8, bold=True, color=cinza_t),
         par('NOME COMPLETO DO RESPONSÁVEL FAMILIAR', size=8, bold=True, color=cinza_t)],
        [par(visita.get('cpf_rf', '—'), size=10, bold=True),
         par(visita.get('nome_rf', '—'), size=10, bold=True)],
        [par('LOGRADOURO / ENDEREÇO', size=8, bold=True, color=cinza_t),
         par('BAIRRO / ZONA', size=8, bold=True, color=cinza_t)],
        [par(endereco, size=9),
         par(f"{visita.get('bairro', '—')} ({visita.get('zona', 'Urbana')})", size=9)],
        [par('PONTO DE REFERÊNCIA', size=8, bold=True, color=cinza_t),
         par('TELEFONES DE CONTATO', size=8, bold=True, color=cinza_t)],
        [par(visita.get('referencia') or '—', size=9),
         par(tels, size=9)],
    ]
    dt = Table(dados, colWidths=[8.5*cm, 8.5*cm])
    dt.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), verde_claro),
        ('BACKGROUND', (0, 2), (-1, 2), verde_claro),
        ('BACKGROUND', (0, 4), (-1, 4), verde_claro),
        ('BOX',    (0, 0), (-1, -1), 0.5, verde_escuro),
        ('GRID',   (0, 0), (-1, -1), 0.3, rl_colors.HexColor('#D1D5DB')),
        ('TOPPADDING',    (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING',   (0, 0), (-1, -1), 6),
    ]))
    story.append(dt)
    story.append(Spacer(1, 0.4*cm))

    # ── Banner Secção 2: Motivo e Dados Administrativos ─────────────────────
    hdr_sec2 = Table([[par('2. DETALHES DA SOLICITAÇÃO E MOTIVO', size=10, bold=True, color=branco, align='CENTER')]], colWidths=[17*cm])
    hdr_sec2.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), verde_escuro),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(hdr_sec2)

    criado_raw = visita.get('criado_em', '')
    criado_fmt = ''
    if criado_raw:
        try:
            criado_fmt = datetime.fromisoformat(criado_raw[:19]).strftime('%d/%m/%Y %H:%M')
        except Exception:
            criado_fmt = criado_raw[:10]

    sol_nome  = (dict(solicitante).get('nome')) if solicitante else '—'
    resp_nome = (dict(responsavel).get('nome')) if responsavel else 'Não atribuído'
    is_as     = bool(responsavel and dict(responsavel).get('perfil') == 'assistente_social')
    lbl_resp  = 'ASSISTENTE SOCIAL DESIGNADA' if is_as else 'ENTREVISTADOR / AS RESPONSÁVEL'
    resp_nome_exib = f"{resp_nome} (Serviço Social)" if (is_as and resp_nome != 'Não atribuído') else resp_nome

    adm_dados = [
        [par('MOTIVO PRINCIPAL DA VISITA', size=8, bold=True, color=cinza_t),
         par('DATA DA SOLICITAÇÃO', size=8, bold=True, color=cinza_t)],
        [par(visita.get('motivo', '—'), size=10, bold=True, color=verde_escuro),
         par(criado_fmt, size=9)],
        [par('SOLICITANTE DO REGISTRO', size=8, bold=True, color=cinza_t),
         par(lbl_resp, size=8, bold=True, color=roxo if is_as else cinza_t)],
        [par(sol_nome, size=9),
         par(resp_nome_exib, size=9, bold=True, color=roxo if is_as else rl_colors.black)],
    ]
    at = Table(adm_dados, colWidths=[9.5*cm, 7.5*cm])
    at.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), verde_claro),
        ('BACKGROUND', (0, 2), (-1, 2), verde_claro),
        ('BOX',   (0, 0), (-1, -1), 0.5, verde_escuro),
        ('GRID',  (0, 0), (-1, -1), 0.3, rl_colors.HexColor('#D1D5DB')),
        ('TOPPADDING',    (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING',   (0, 0), (-1, -1), 6),
    ]))
    story.append(at)
    story.append(Spacer(1, 0.4*cm))

    # ── Observações da Visita ────────────────────────────────────────────────
    obs = visita.get('observacoes')
    if obs:
        story.append(par('OBSERVAÇÕES ADICIONAIS:', size=9, bold=True, color=verde_escuro))
        story.append(par(obs, size=9))
        story.append(Spacer(1, 0.3*cm))

    # ── Parecer Técnico Assistencial (Serviço Social) ────────────────────────
    parecer_txt = visita.get('parecer_tecnico_txt')
    if parecer_txt:
        hdr_parecer = Table([[par('PARECER TÉCNICO ASSISTENCIAL / SERVIÇO SOCIAL', size=9, bold=True, color=branco, align='CENTER')]], colWidths=[17*cm])
        hdr_parecer.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), verde_escuro),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.append(hdr_parecer)

        box_parecer = Table([[par(parecer_txt, size=8.5, color=cinza_t, align='JUSTIFY')]], colWidths=[17*cm])
        box_parecer.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), cinza_fundo),
            ('BOX', (0, 0), (-1, -1), 0.5, verde_escuro),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ]))
        story.append(box_parecer)
        story.append(Spacer(1, 0.4*cm))

    # ── Texto de Orientação Institucional (Configurável no Admin) ────────────
    orientacao_txt = cfg.get('visita_orientacao_texto')
    if orientacao_txt:
        hdr_orient = Table([[par('ORIENTAÇÕES INSTITUCIONAIS PARA A VISITA', size=9, bold=True, color=branco, align='CENTER')]], colWidths=[17*cm])
        hdr_orient.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), roxo),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.append(hdr_orient)

        box_orient = Table([[par(orientacao_txt, size=8.5, color=cinza_t, align='JUSTIFY')]], colWidths=[17*cm])
        box_orient.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), cinza_fundo),
            ('BOX', (0, 0), (-1, -1), 0.5, roxo),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ]))
        story.append(box_orient)
        story.append(Spacer(1, 0.4*cm))

    # ── Assinaturas Oficiais (Configuráveis no Admin) ────────────────────────
    story.append(Spacer(1, 0.8*cm))
    if is_as:
        lbl_ass1 = 'Assinatura da Assistente Social Designada'
    else:
        lbl_ass1 = cfg.get('visita_assinatura_1', 'Assinatura do Entrevistador / Assistente Social')
    lbl_ass2 = cfg.get('visita_assinatura_2', 'Assinatura do Responsável Familiar (RF)')

    sig = Table([
        [par('', size=14), par('', size=14), par('', size=14)],
        [par(lbl_ass1, size=8.5, bold=True, align='CENTER'),
         par('', size=8.5),
         par(lbl_ass2, size=8.5, bold=True, align='CENTER')],
        [par(resp_nome, size=8, color=cinza_t, align='CENTER'),
         par('', size=8),
         par(visita.get('nome_rf', ''), size=8, color=cinza_t, align='CENTER')],
    ], colWidths=[7.5*cm, 2*cm, 7.5*cm])
    sig.setStyle(TableStyle([
        ('ALIGN',         (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN',        (0, 0), (-1, -1), 'BOTTOM'),
        ('LINEBELOW',     (0, 0), (0, 0),   1.0, verde_escuro),
        ('LINEBELOW',     (2, 0), (2, 0),   1.0, verde_escuro),
        ('TOPPADDING',    (0, 0), (-1, 0),  16),
        ('BOTTOMPADDING', (0, 0), (-1, 0),  2),
    ]))
    story.append(sig)
    story.append(Spacer(1, 0.6*cm))

    # ── Rodapé Oficial ───────────────────────────────────────────────────────
    img_ftr_path = os.path.join(LOGOS_DIR, 'rodape_visita.png')
    if os.path.exists(img_ftr_path):
        try:
            story.append(Spacer(1, 0.4*cm))
            story.append(RLImage(img_ftr_path, width=17*cm, height=1.6*cm))
        except Exception:
            pass
    else:
        rodape_txt = cfg.get('visita_rodape_txt', cfg.get('rodape', ''))
        municipio  = cfg.get('municipio', 'Tomé-Açu/PA')
        conteudo_rodape = f"{cfg.get('setor_nome', 'Setor do Cadastro Único / PBF')}  |  {rodape_txt}  |  {municipio}"
        
        rodape_tbl = Table([[par(conteudo_rodape, size=7.5, color=branco, align='CENTER')]], colWidths=[17*cm])
        rodape_tbl.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), verde_escuro),
            ('TOPPADDING',    (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ]))
        story.append(rodape_tbl)

    return story


def gerar_pdf_visita(visita_id: int):
    """Gera o PDF da solicitação e retorna (bytes, numero_vd) ou (None, None)."""
    conn = get_db()
    visita = _fetchone(conn, "SELECT * FROM solicitacoes_visita WHERE id=?", (visita_id,))
    if not visita:
        conn.close()
        return None, None
    solicitante = _fetchone(conn, "SELECT nome FROM usuarios WHERE id=?",
                            (visita['solicitante_id'],))
    responsavel = None
    if visita['responsavel_id']:
        responsavel = _fetchone(conn, "SELECT id, nome, perfil FROM usuarios WHERE id=?",
                                (visita['responsavel_id'],))
    cfg = get_config()
    conn.close()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=2*cm, rightMargin=2*cm,
                            topMargin=2*cm, bottomMargin=2*cm)
    story = _build_pdf_story(visita, solicitante, responsavel, cfg)
    doc.build(story)
    numero_vd = (dict(visita).get('numero_vd')) or f"visita-{visita_id}"
    return buf.getvalue(), numero_vd


def gerar_pdf_resumo_visitas(visitas, tipo_resumo: str, filtros: dict, usuario_emissor: dict, cfg: dict, totais: dict) -> bytes:
    """Gera o PDF de resumo das solicitações de visita (Solicitadas, Em Atraso, Realizadas ou Geral)."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, KeepTogether
    from reportlab.platypus import Image as RLImage
    from reportlab.lib import colors as rl_colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT

    output = io.BytesIO()
    doc = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        leftMargin=1.0*cm,
        rightMargin=1.0*cm,
        topMargin=0.8*cm,
        bottomMargin=0.8*cm
    )

    verde_escuro = rl_colors.HexColor('#00542A')
    vermelho = rl_colors.HexColor('#991B1B')
    ambar = rl_colors.HexColor('#B45309')
    roxo = rl_colors.HexColor('#783DB2')
    cinza_fundo = rl_colors.HexColor('#F8FAFC')
    cinza_texto = rl_colors.HexColor('#475569')
    cinza_borda = rl_colors.HexColor('#CBD5E1')
    branco = rl_colors.white

    styles = getSampleStyleSheet()
    
    st_title = ParagraphStyle('RTitle', fontName='Helvetica-Bold', fontSize=11.5, leading=13.5, alignment=TA_CENTER)
    st_subtitle = ParagraphStyle('RSubtitle', fontName='Helvetica', fontSize=7.5, leading=9.5, textColor=cinza_texto, alignment=TA_CENTER)
    st_kpi_num = ParagraphStyle('RKpiNum', fontName='Helvetica-Bold', fontSize=12, leading=14, alignment=TA_CENTER)
    st_kpi_lbl = ParagraphStyle('RKpiLbl', fontName='Helvetica-Bold', fontSize=6.5, leading=8, alignment=TA_CENTER)
    
    st_th = ParagraphStyle('RTh', fontName='Helvetica-Bold', fontSize=7.5, leading=9, textColor=branco, alignment=TA_CENTER)
    st_td = ParagraphStyle('RTd', fontName='Helvetica', fontSize=7, leading=8.5, textColor=rl_colors.HexColor('#0F172A'))
    st_td_bold = ParagraphStyle('RTdBold', fontName='Helvetica-Bold', fontSize=7, leading=8.5, textColor=rl_colors.HexColor('#0F172A'))
    st_td_center = ParagraphStyle('RTdCenter', fontName='Helvetica', fontSize=7, leading=8.5, alignment=TA_CENTER, textColor=rl_colors.HexColor('#0F172A'))

    story = []

    # 1. Cabeçalho Oficial (Timbrado)
    img_hdr_path = os.path.join(app.root_path, 'static', 'report_assets', 'image3.png')
    if not os.path.exists(img_hdr_path):
        img_hdr_path = os.path.join(BASE_DIR, 'static', 'report_assets', 'image3.png')
    if os.path.exists(img_hdr_path):
        try:
            story.append(RLImage(img_hdr_path, width=27.7*cm, height=2.4*cm))
            story.append(Spacer(1, 0.2*cm))
        except Exception:
            pass

    # 2. Título & Tema
    tipo_clean = (tipo_resumo or '').lower().strip()
    if tipo_clean in ('solicitadas', 'pendente', 'pendentes'):
        titulo_doc = "RESUMO DE VISITAS DOMICILIARES SOLICITADAS (NOVAS SOLICITAÇÕES)"
        cor_tema = ambar
    elif tipo_clean in ('atrasadas', 'atrasada', 'atraso'):
        titulo_doc = "RESUMO DE VISITAS DOMICILIARES EM ATRASO (SLA EXCEDIDO)"
        cor_tema = vermelho
    elif tipo_clean in ('realizadas', 'realizada'):
        titulo_doc = "RESUMO DE VISITAS DOMICILIARES REALIZADAS"
        cor_tema = verde_escuro
    elif tipo_clean in ('em_andamento', 'andamento'):
        titulo_doc = "RESUMO DE VISITAS DOMICILIARES EM ANDAMENTO"
        cor_tema = roxo
    elif tipo_clean in ('canceladas', 'cancelada'):
        titulo_doc = "RESUMO DE VISITAS DOMICILIARES CANCELADAS"
        cor_tema = vermelho
    else:
        titulo_doc = "RELATÓRIO RESUMO DE SOLICITAÇÕES DE VISITAS DOMICILIARES"
        cor_tema = verde_escuro

    agora_belem = datetime.now(_TZ_BELEM)
    data_emissao_str = agora_belem.strftime('%d/%m/%Y às %H:%M')
    emissor_nome = usuario_emissor.get('nome', 'Usuário do Sistema')
    emissor_perfil = usuario_emissor.get('perfil', '').replace('_', ' ').title()

    filtros_ativos = []
    if filtros.get('data_ini') and filtros.get('data_fim'):
        try:
            d_ini = datetime.strptime(filtros['data_ini'], '%Y-%m-%d').strftime('%d/%m/%Y')
            d_fim = datetime.strptime(filtros['data_fim'], '%Y-%m-%d').strftime('%d/%m/%Y')
            filtros_ativos.append(f"Período: {d_ini} a {d_fim}")
        except Exception:
            filtros_ativos.append(f"Período: {filtros['data_ini']} a {filtros['data_fim']}")
    elif filtros.get('data_ini'):
        try:
            d_ini = datetime.strptime(filtros['data_ini'], '%Y-%m-%d').strftime('%d/%m/%Y')
            filtros_ativos.append(f"A partir de: {d_ini}")
        except Exception:
            pass
    elif filtros.get('data_fim'):
        try:
            d_fim = datetime.strptime(filtros['data_fim'], '%Y-%m-%d').strftime('%d/%m/%Y')
            filtros_ativos.append(f"Até: {d_fim}")
        except Exception:
            pass
        
    if filtros.get('zona'):
        filtros_ativos.append(f"Zona: {filtros['zona']}")
    if filtros.get('bairro'):
        filtros_ativos.append(f"Bairro: {filtros['bairro']}")
    if filtros.get('busca'):
        filtros_ativos.append(f"Busca: \"{filtros['busca']}\"")
        
    subtitulo_info = f"Emissão: {data_emissao_str}  |  Emitido por: {emissor_nome} ({emissor_perfil})"
    if filtros_ativos:
        subtitulo_info += f"  |  Filtros: {' · '.join(filtros_ativos)}"

    title_p = Paragraph(f"<font color='{cor_tema.hexval()}'>{titulo_doc}</font>", st_title)
    sub_p = Paragraph(subtitulo_info, st_subtitle)
    
    title_tbl = Table([[title_p], [sub_p]], colWidths=[27.7*cm])
    title_tbl.setStyle(TableStyle([
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('BOTTOMPADDING', (0,0), (-1,-1), 1),
        ('TOPPADDING', (0,0), (-1,-1), 1),
    ]))
    story.append(title_tbl)
    story.append(Spacer(1, 0.25*cm))

    # 3. Bloco de Indicadores KPI
    tot_listado = len(visitas)
    tot_sol = totais.get('Pendente', 0)
    tot_atr = totais.get('Atrasada', 0)
    tot_rea = totais.get('Realizada', 0)
    tot_and = totais.get('Em Andamento', 0)

    kpi_data = [
        [
            Paragraph(f"<font color='#1E3A8A'>{tot_listado}</font>", st_kpi_num),
            Paragraph(f"<font color='#B45309'>{tot_sol}</font>", st_kpi_num),
            Paragraph(f"<font color='#B91C1C'>{tot_atr}</font>", st_kpi_num),
            Paragraph(f"<font color='#00542A'>{tot_rea}</font>", st_kpi_num),
            Paragraph(f"<font color='#581C87'>{tot_and}</font>", st_kpi_num),
        ],
        [
            Paragraph("<font color='#1E3A8A'>TOTAL NO RESUMO</font>", st_kpi_lbl),
            Paragraph("<font color='#B45309'>SOLICITADAS (PENDENTES)</font>", st_kpi_lbl),
            Paragraph("<font color='#B91C1C'>EM ATRASO (SLA)</font>", st_kpi_lbl),
            Paragraph("<font color='#00542A'>VISITAS REALIZADAS</font>", st_kpi_lbl),
            Paragraph("<font color='#581C87'>EM ANDAMENTO</font>", st_kpi_lbl),
        ]
    ]
    kpi_tbl = Table(kpi_data, colWidths=[5.54*cm]*5)
    kpi_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), rl_colors.HexColor('#EFF6FF')),
        ('BACKGROUND', (1, 0), (1, -1), rl_colors.HexColor('#FFFBEB')),
        ('BACKGROUND', (2, 0), (2, -1), rl_colors.HexColor('#FEF2F2')),
        ('BACKGROUND', (3, 0), (3, -1), rl_colors.HexColor('#F0FDF4')),
        ('BACKGROUND', (4, 0), (4, -1), rl_colors.HexColor('#FAF5FF')),
        ('BOX', (0, 0), (0, -1), 0.5, rl_colors.HexColor('#BFDBFE')),
        ('BOX', (1, 0), (1, -1), 0.5, rl_colors.HexColor('#FDE68A')),
        ('BOX', (2, 0), (2, -1), 0.5, rl_colors.HexColor('#FCA5A5')),
        ('BOX', (3, 0), (3, -1), 0.5, rl_colors.HexColor('#86EFAC')),
        ('BOX', (4, 0), (4, -1), 0.5, rl_colors.HexColor('#DDD6FE')),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]))
    story.append(kpi_tbl)
    story.append(Spacer(1, 0.3*cm))

    # 4. Tabela de Solicitações de Visita
    headers = [
        Paragraph("<b>Nº VD</b>", st_th),
        Paragraph("<b>DATA</b>", st_th),
        Paragraph("<b>CPF DO RF</b>", st_th),
        Paragraph("<b>RESPONSÁVEL FAMILIAR (RF)</b>", st_th),
        Paragraph("<b>BAIRRO / ZONA</b>", st_th),
        Paragraph("<b>MOTIVO DA VISITA</b>", st_th),
        Paragraph("<b>SOLICITANTE</b>", st_th),
        Paragraph("<b>RESPONSÁVEL</b>", st_th),
        Paragraph("<b>SITUAÇÃO</b>", st_th),
    ]
    
    table_rows = [headers]
    col_widths = [2.6*cm, 1.8*cm, 2.6*cm, 4.8*cm, 3.4*cm, 4.3*cm, 2.9*cm, 3.1*cm, 2.2*cm]

    if not visitas:
        table_rows.append([
            Paragraph("Nenhuma solicitação de visita encontrada para os critérios selecionados.", st_td_center),
            "", "", "", "", "", "", "", ""
        ])
    else:
        for v in visitas:
            v_dict = dict(v)
            num_vd = v_dict.get('numero_vd') or f"#{v_dict.get('id', '')}"
            criado_raw = str(v_dict.get('criado_em', ''))[:10]
            try:
                dt_c = datetime.strptime(criado_raw, '%Y-%m-%d')
                data_sol_fmt = dt_c.strftime('%d/%m/%Y')
            except Exception:
                data_sol_fmt = criado_raw or '—'

            cpf_fmt = v_dict.get('cpf_rf', '—')
            nome_rf = v_dict.get('nome_rf', '—')
            bairro_str = f"{v_dict.get('bairro') or '—'}<br/><font color='#64748B' size=6>({v_dict.get('zona') or 'Urbana'})</font>"
            motivo_str = v_dict.get('motivo') or '—'
            solicitante_str = v_dict.get('solicitante_nome') or '—'
            
            resp_nome = v_dict.get('responsavel_nome') or 'Não atribuído'
            if v_dict.get('responsavel_perfil') == 'assistente_social':
                resp_str = f"<b>{resp_nome}</b><br/><font color='#783DB2' size=6><b>[Serviço Social]</b></font>"
            else:
                resp_str = resp_nome

            st_val = v_dict.get('status', 'Pendente')
            if st_val == 'Realizada':
                dt_real = str(v_dict.get('data_realizada', ''))[:10]
                dt_real_fmt = ''
                if dt_real:
                    try:
                        dt_real_fmt = datetime.strptime(dt_real, '%Y-%m-%d').strftime('%d/%m/%Y')
                    except Exception:
                        dt_real_fmt = dt_real
                status_cell = f"<font color='#00542A'><b>Realizada</b></font>" + (f"<br/><font color='#64748B' size=6>{dt_real_fmt}</font>" if dt_real_fmt else "")
            elif v_dict.get('atrasada'):
                dias_atr = v_dict.get('dias_atraso', 0)
                status_cell = f"<font color='#B91C1C'><b>Atrasada</b></font><br/><font color='#B91C1C' size=6><b>({dias_atr}d atraso)</b></font>"
            elif st_val == 'Pendente':
                status_cell = "<font color='#B45309'><b>Pendente</b></font>"
            elif st_val == 'Em Andamento':
                status_cell = "<font color='#5E2D91'><b>Em Andamento</b></font>"
            elif st_val == 'Cancelada':
                status_cell = "<font color='#991B1B'><b>Cancelada</b></font>"
            else:
                status_cell = st_val

            table_rows.append([
                Paragraph(f"<b>{num_vd}</b>", st_td_bold),
                Paragraph(data_sol_fmt, st_td_center),
                Paragraph(cpf_fmt, st_td_center),
                Paragraph(nome_rf, st_td_bold),
                Paragraph(bairro_str, st_td),
                Paragraph(motivo_str, st_td),
                Paragraph(solicitante_str, st_td),
                Paragraph(resp_str, st_td),
                Paragraph(status_cell, st_td_center),
            ])

    visitas_tbl = Table(table_rows, colWidths=col_widths, repeatRows=1)
    
    t_style = [
        ('BACKGROUND', (0, 0), (-1, 0), cor_tema),
        ('GRID', (0, 0), (-1, -1), 0.3, cinza_borda),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
    ]

    for row_idx in range(1, len(table_rows)):
        if row_idx % 2 == 0:
            t_style.append(('BACKGROUND', (0, row_idx), (-1, row_idx), cinza_fundo))
        if visitas and row_idx - 1 < len(visitas):
            v_cur = dict(visitas[row_idx - 1])
            if v_cur.get('atrasada') and tipo_clean not in ('atrasadas', 'atrasada', 'atraso'):
                t_style.append(('BACKGROUND', (0, row_idx), (-1, row_idx), rl_colors.HexColor('#FEF2F2')))

    if not visitas:
        t_style.append(('SPAN', (0, 1), (-1, 1)))
        t_style.append(('ALIGN', (0, 1), (-1, 1), 'CENTER'))

    visitas_tbl.setStyle(TableStyle(t_style))
    story.append(visitas_tbl)
    story.append(Spacer(1, 0.4*cm))

    # 5. Distribuição por Motivo & Assinaturas
    por_motivo = {}
    for v in visitas:
        m = dict(v).get('motivo') or 'Não informado'
        por_motivo[m] = por_motivo.get(m, 0) + 1

    motivos_rows = [
        [Paragraph("<b>DISTRIBUIÇÃO POR MOTIVO</b>", st_th), Paragraph("<b>QTD</b>", st_th)]
    ]
    for m_nome, m_qtd in sorted(por_motivo.items(), key=lambda x: x[1], reverse=True):
        motivos_rows.append([
            Paragraph(m_nome, st_td),
            Paragraph(f"<b>{m_qtd:02d}</b>", st_td_center)
        ])
    if not por_motivo:
        motivos_rows.append([Paragraph("Nenhum dado", st_td_center), Paragraph("0", st_td_center)])

    motivos_tbl = Table(motivos_rows, colWidths=[9.0*cm, 2.0*cm])
    motivos_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), cor_tema),
        ('GRID', (0, 0), (-1, -1), 0.3, cinza_borda),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]))

    lbl_sig1 = f"{emissor_nome}<br/><font color='#64748B' size=6.5>Responsável pela Emissão ({emissor_perfil})</font>"
    lbl_sig2 = "Coordenação do Cadastro Único / SETAS<br/><font color='#64748B' size=6.5>Visto da Gestão Municipal</font>"
    
    sig_tbl = Table([
        [Paragraph("", st_td_center), Paragraph("", st_td_center)],
        [Paragraph(lbl_sig1, st_td_center), Paragraph(lbl_sig2, st_td_center)]
    ], colWidths=[7.5*cm, 7.5*cm])
    sig_tbl.setStyle(TableStyle([
        ('LINEBELOW', (0, 0), (0, 0), 0.8, verde_escuro),
        ('LINEBELOW', (1, 0), (1, 0), 0.8, verde_escuro),
        ('TOPPADDING', (0, 0), (-1, 0), 16),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 2),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
    ]))

    bottom_tbl = Table([
        [motivos_tbl, Paragraph("", st_td), sig_tbl]
    ], colWidths=[11.0*cm, 1.7*cm, 15.0*cm])
    bottom_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))

    story.append(KeepTogether([bottom_tbl]))

    # 6. Rodapé Oficial
    img_ftr_path = os.path.join(app.root_path, 'static', 'report_assets', 'image4.png')
    if not os.path.exists(img_ftr_path):
        img_ftr_path = os.path.join(BASE_DIR, 'static', 'report_assets', 'image4.png')
    if os.path.exists(img_ftr_path):
        try:
            story.append(Spacer(1, 0.3*cm))
            story.append(RLImage(img_ftr_path, width=27.7*cm, height=1.2*cm))
        except Exception:
            pass

    doc.build(story)
    output.seek(0)
    return output.getvalue()


def _gerar_numero_vd(conn, ano: int) -> str:
    """
    Incrementa atomicamente o contador de VD para o ano e retorna
    o número no formato 'VD-AAAA-NNNNNN'.
    Lança ValueError('limite_anual') se o contador atingir 999999.
    """
    if _is_pg():
        row = _fetchone(conn,
            "SELECT ultimo_numero FROM visita_contadores WHERE ano = %s FOR UPDATE",
            (ano,)
        )
        if row is None:
            _exec(conn,
                "INSERT INTO visita_contadores (ano, ultimo_numero) VALUES (%s, 1)",
                (ano,)
            )
            proximo = 1
        else:
            proximo = row['ultimo_numero'] + 1
            if proximo > 999999:
                raise ValueError("limite_anual")
            _exec(conn,
                "UPDATE visita_contadores SET ultimo_numero = %s WHERE ano = %s",
                (proximo, ano)
            )
    else:
        row = _fetchone(conn,
            "SELECT ultimo_numero FROM visita_contadores WHERE ano = ?",
            (ano,)
        )
        if row is None:
            _exec(conn,
                "INSERT INTO visita_contadores (ano, ultimo_numero) VALUES (?, 1)",
                (ano,)
            )
            proximo = 1
        else:
            proximo = row['ultimo_numero'] + 1
            if proximo > 999999:
                raise ValueError("limite_anual")
            _exec(conn,
                "UPDATE visita_contadores SET ultimo_numero = ? WHERE ano = ?",
                (proximo, ano)
            )
    return f"VD-{ano}-{proximo:06d}"


def _assegurar_colunas_usuarios_conn(conn):
    """Garante imediatamente que as colunas de segurança, integridade SAGICAD e tentativas existam em usuarios."""
    if _is_pg():
        sqls = [
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS tentativas_login INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS bloqueado_ate TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS unidade TEXT DEFAULT 'Tomé-Açu (Sede)'",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS email TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS telefone TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS ativo INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS termo_aceito_em TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS session_token TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS senha_alterada_em TEXT",
        ]
    else:
        sqls = [
            "ALTER TABLE usuarios ADD COLUMN tentativas_login INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE usuarios ADD COLUMN bloqueado_ate TEXT",
            "ALTER TABLE usuarios ADD COLUMN unidade TEXT DEFAULT 'Tomé-Açu (Sede)'",
            "ALTER TABLE usuarios ADD COLUMN email TEXT",
            "ALTER TABLE usuarios ADD COLUMN telefone TEXT",
            "ALTER TABLE usuarios ADD COLUMN ativo INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE usuarios ADD COLUMN termo_aceito_em TEXT",
            "ALTER TABLE usuarios ADD COLUMN session_token TEXT",
            "ALTER TABLE usuarios ADD COLUMN senha_alterada_em TEXT",
        ]
    cur = conn.cursor()
    for sql in sqls:
        try:
            cur.execute(sql)
            if not getattr(conn, 'autocommit', False):
                conn.commit()
        except Exception:
            if not getattr(conn, 'autocommit', False):
                try:
                    conn.rollback()
                except Exception:
                    pass


def init_db():
    conn = get_db()
    if _is_pg():
        cur = conn.cursor()
        cur.execute('''CREATE TABLE IF NOT EXISTS usuarios (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            login TEXT UNIQUE NOT NULL,
            senha TEXT NOT NULL,
            perfil TEXT NOT NULL DEFAULT 'entrevistador',
            acesso_sibec INTEGER NOT NULL DEFAULT 0,
            trocar_senha INTEGER NOT NULL DEFAULT 0,
            email TEXT,
            telefone TEXT,
            unidade TEXT DEFAULT 'Tomé-Açu (Sede)',
            tentativas_login INTEGER NOT NULL DEFAULT 0,
            bloqueado_ate TEXT,
            senha_alterada_em TEXT
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS atendimentos (
            id SERIAL PRIMARY KEY,
            data TEXT NOT NULL,
            cpf TEXT NOT NULL,
            nome_rf TEXT NOT NULL,
            bairro TEXT,
            origem TEXT NOT NULL,
            tipos TEXT NOT NULL,
            usuario_id INTEGER NOT NULL,
            criado_em TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS audit_log (
            id SERIAL PRIMARY KEY,
            usuario_id INTEGER,
            usuario_nome TEXT,
            acao TEXT NOT NULL,
            detalhe TEXT,
            ip TEXT,
            criado_em TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS config_relatorio (
            chave TEXT PRIMARY KEY,
            valor TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS solicitacoes_visita (
            id                  SERIAL PRIMARY KEY,
            cpf_rf              TEXT NOT NULL,
            nome_rf             TEXT NOT NULL,
            logradouro          TEXT NOT NULL DEFAULT '',
            numero              TEXT NOT NULL DEFAULT '',
            complemento         TEXT,
            bairro              TEXT NOT NULL DEFAULT '',
            referencia          TEXT,
            zona                TEXT NOT NULL DEFAULT 'Urbana',
            motivo              TEXT NOT NULL,
            data_realizada      TEXT,
            status              TEXT NOT NULL DEFAULT 'Pendente',
            solicitante_id      INTEGER NOT NULL REFERENCES usuarios(id),
            responsavel_id      INTEGER REFERENCES usuarios(id),
            observacoes         TEXT,
            motivo_cancelamento TEXT,
            anexo_url           TEXT,
            anexo_nome          TEXT,
            atendimento_id      INTEGER,
            tipo_competencia    TEXT NOT NULL DEFAULT 'cadastral',
            motivo_encaminhamento TEXT,
            parecer_social      TEXT,
            atribuido_para      INTEGER REFERENCES usuarios(id),
            data_encaminhamento TEXT,
            criado_em           TEXT NOT NULL,
            atualizado_em       TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS visita_contadores (
            ano             INTEGER PRIMARY KEY,
            ultimo_numero   INTEGER NOT NULL DEFAULT 0
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS visita_fotos (
            id              SERIAL PRIMARY KEY,
            solicitacao_id  INTEGER NOT NULL REFERENCES solicitacoes_visita(id) ON DELETE CASCADE,
            url             TEXT NOT NULL,
            nome_arquivo    TEXT NOT NULL,
            criado_em       TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS documentos_editaveis (
            id                      SERIAL PRIMARY KEY,
            titulo                  TEXT NOT NULL,
            tipo                    TEXT NOT NULL DEFAULT 'memorando',
            conteudo_html           TEXT NOT NULL,
            atendimento_id          INTEGER,
            visita_id               INTEGER,
            cpf_rf                  TEXT,
            nome_rf                 TEXT,
            criador_id              INTEGER REFERENCES usuarios(id),
            criado_em               TEXT NOT NULL,
            atualizado_em           TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS arquivos_anexos (
            id                      SERIAL PRIMARY KEY,
            caminho_relativo        TEXT UNIQUE NOT NULL,
            nome_arquivo            TEXT NOT NULL,
            mime_type               TEXT NOT NULL,
            conteudo_base64         TEXT NOT NULL,
            tamanho_bytes           INTEGER NOT NULL,
            criado_em               TEXT NOT NULL
        )''')
        cur.execute('''CREATE INDEX IF NOT EXISTS idx_arquivos_anexos_caminho ON arquivos_anexos(caminho_relativo)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS notificacoes_usuario (
            id              SERIAL PRIMARY KEY,
            usuario_id      INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            titulo          TEXT NOT NULL,
            mensagem        TEXT NOT NULL,
            link            TEXT,
            tipo            TEXT NOT NULL DEFAULT 'visita_concluida',
            lida            INTEGER NOT NULL DEFAULT 0,
            criado_em       TEXT NOT NULL
        )''')
        cur.execute('''CREATE INDEX IF NOT EXISTS idx_notificacoes_usuario_uid ON notificacoes_usuario(usuario_id)''')

        # Tabela oficial da Folha de Pagamento do Bolsa Família (PBF / SIBEC)
        cur.execute('''CREATE TABLE IF NOT EXISTS beneficiarios_pbf (
            id                  SERIAL PRIMARY KEY,
            cpf                 TEXT UNIQUE NOT NULL,
            codigo_familiar     TEXT,
            nis                 TEXT,
            nome_rf             TEXT NOT NULL,
            endereco            TEXT,
            bairro              TEXT,
            cep                 TEXT,
            telefone            TEXT,
            renda_per_capita    TEXT,
            qtd_membros         INTEGER,
            valor_beneficio     TEXT,
            situacao_beneficio  TEXT,
            competencia_folha   TEXT,
            criado_em           TEXT NOT NULL,
            atualizado_em       TEXT NOT NULL
        )''')
        cur.execute('''CREATE INDEX IF NOT EXISTS idx_beneficiarios_pbf_cpf ON beneficiarios_pbf(cpf)''')
        cur.execute('''CREATE INDEX IF NOT EXISTS idx_beneficiarios_pbf_codfam ON beneficiarios_pbf(codigo_familiar)''')
        cur.execute('''CREATE INDEX IF NOT EXISTS idx_beneficiarios_pbf_nome ON beneficiarios_pbf(nome_rf)''')
        # Migrações seguras para PostgreSQL — executa com autocommit individual para garantir persistência imediata
        try:
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            conn.autocommit = True
        except Exception:
            pass

        migracoes = [
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS unidade TEXT DEFAULT 'Tomé-Açu (Sede)'",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS email TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS telefone TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS atendimento_id INTEGER",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS anexo_url TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS anexo_nome TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS logradouro TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS numero TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS complemento TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS bairro TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS referencia TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS zona TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS motivo_especificado TEXT",
            "ALTER TABLE solicitacoes_visita ALTER COLUMN endereco DROP NOT NULL",
            "ALTER TABLE solicitacoes_visita ALTER COLUMN motivo DROP NOT NULL",
            "ALTER TABLE solicitacoes_visita ALTER COLUMN data_prevista DROP NOT NULL",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS numero_vd TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_as_url TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_as_nome TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS telefone1 TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS telefone2 TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS orgao_encaminhador TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS orgao_outro TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS numero_oficio TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS data_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS servidor_encaminhador TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS motivo_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS obs_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS situacao_encaminhamento TEXT DEFAULT 'Atendido'",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS bairro TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS codigo_familiar TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS qtd_membros INTEGER",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS renda_per_capita TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS tentativas_login INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS bloqueado_ate TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_tecnico_txt TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS tipo_competencia TEXT DEFAULT 'cadastral'",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS motivo_encaminhamento TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_social TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS atribuido_para INTEGER",
            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS data_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS nis TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS endereco TEXT",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS beneficiario_pbf INTEGER DEFAULT 0",
            "ALTER TABLE atendimentos ADD COLUMN IF NOT EXISTS valor_beneficio_pbf TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS ativo INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS termo_aceito_em TEXT",
            "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS session_token TEXT",
            "CREATE INDEX IF NOT EXISTS idx_atendimentos_data_uid ON atendimentos(data, usuario_id)",
            "CREATE INDEX IF NOT EXISTS idx_atendimentos_cpf ON atendimentos(cpf)",
            "CREATE INDEX IF NOT EXISTS idx_atendimentos_codfam ON atendimentos(codigo_familiar)",
            "CREATE INDEX IF NOT EXISTS idx_visitas_status_criado ON solicitacoes_visita(status, criado_em)",
            "CREATE INDEX IF NOT EXISTS idx_audit_log_criado_em ON audit_log(criado_em)",
            "CREATE INDEX IF NOT EXISTS idx_audit_log_uid_acao ON audit_log(usuario_id, acao)",
        ]
        for col_sql in migracoes:
            try:
                cur.execute(col_sql)
                if not getattr(conn, 'autocommit', False):
                    conn.commit()
            except Exception as ex_m:
                if not getattr(conn, 'autocommit', False):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                app.logger.warning(f"[MIGRATION PG] {col_sql} ignorado/falhou: {ex_m}")

        # Insere configurações padrão do relatório se não existirem
        defaults = _config_defaults()
        for chave, valor in defaults.items():
            try:
                cur.execute(
                    "INSERT INTO config_relatorio (chave, valor) VALUES (%s, %s) ON CONFLICT (chave) DO NOTHING",
                    (chave, valor)
                )
            except Exception:
                pass

        try:
            cur.execute("SELECT COUNT(*) as n FROM usuarios WHERE login='admin'")
            row = cur.fetchone()
            if not row or row.get('n', 0) == 0:
                cur.execute(
                    "INSERT INTO usuarios (nome,login,senha,perfil,acesso_sibec,trocar_senha) VALUES (%s,%s,%s,%s,%s,%s)",
                    ('Administrador', 'admin', generate_password_hash('admin123'), 'admin', 1, 1)
                )
        except Exception:
            pass

        # Sincroniza sequências SERIAL do PostgreSQL para MAX(id)
        tabelas_seq = [
            'usuarios', 'atendimentos', 'solicitacoes_visita',
            'audit_log', 'visita_fotos', 'documentos_editaveis',
            'arquivos_anexos', 'notificacoes_usuario', 'beneficiarios_pbf'
        ]
        for t in tabelas_seq:
            try:
                cur.execute(f"DO $$ BEGIN IF pg_get_serial_sequence('{t}', 'id') IS NOT NULL THEN PERFORM setval(pg_get_serial_sequence('{t}', 'id'), COALESCE((SELECT MAX(id) FROM {t}), 1)); END IF; END $$;")
            except Exception:
                pass

        # Ativa Row Level Security (RLS) para proteger todas as tabelas contra acesso público não autorizado via Supabase API
        tabelas_rls = [
            'usuarios', 'atendimentos', 'solicitacoes_visita',
            'audit_log', 'config_relatorio', 'visita_contadores',
            'visita_fotos', 'documentos_editaveis', 'arquivos_anexos',
            'notificacoes_usuario', 'beneficiarios_pbf'
        ]
        for t in tabelas_rls:
            try:
                cur.execute(f'ALTER TABLE public."{t}" ENABLE ROW LEVEL SECURITY;')
            except Exception:
                pass

        # Garante que qualquer tabela existente no schema public tenha RLS ativado E política total para a aplicação
        try:
            cur.execute("""
                DO $$ 
                DECLARE 
                    tbl RECORD;
                BEGIN 
                    FOR tbl IN (SELECT tablename FROM pg_tables WHERE schemaname = 'public') LOOP 
                        BEGIN
                            EXECUTE 'ALTER TABLE public."' || tbl.tablename || '" ENABLE ROW LEVEL SECURITY;'; 
                        EXCEPTION WHEN OTHERS THEN NULL;
                        END;
                        BEGIN
                            EXECUTE 'CREATE POLICY "app_permitir_tudo_' || tbl.tablename || '" ON public."' || tbl.tablename || '" FOR ALL USING (true) WITH CHECK (true);';
                        EXCEPTION WHEN OTHERS THEN NULL;
                        END;
                    END LOOP; 
                END $$;
            """)
        except Exception:
            pass

        try:
            conn.commit()
        except Exception:
            pass
        conn.close()
    else:
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS usuarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            login TEXT UNIQUE NOT NULL,
            senha TEXT NOT NULL,
            perfil TEXT NOT NULL DEFAULT 'entrevistador',
            acesso_sibec INTEGER NOT NULL DEFAULT 0,
            trocar_senha INTEGER NOT NULL DEFAULT 0,
            email TEXT,
            telefone TEXT,
            unidade TEXT DEFAULT 'Tomé-Açu (Sede)',
            tentativas_login INTEGER NOT NULL DEFAULT 0,
            bloqueado_ate TEXT,
            senha_alterada_em TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS atendimentos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TEXT NOT NULL,
            cpf TEXT NOT NULL,
            nome_rf TEXT NOT NULL,
            origem TEXT NOT NULL,
            tipos TEXT NOT NULL,
            usuario_id INTEGER NOT NULL,
            criado_em TEXT NOT NULL,
            orgao_encaminhador TEXT,
            orgao_outro TEXT,
            numero_oficio TEXT,
            data_encaminhamento TEXT,
            servidor_encaminhador TEXT,
            motivo_encaminhamento TEXT,
            obs_encaminhamento TEXT,
            situacao_encaminhamento TEXT DEFAULT 'Atendido',
            FOREIGN KEY(usuario_id) REFERENCES usuarios(id)
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER,
            usuario_nome TEXT,
            acao TEXT NOT NULL,
            detalhe TEXT,
            ip TEXT,
            criado_em TEXT NOT NULL
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS config_relatorio (
            chave TEXT PRIMARY KEY,
            valor TEXT NOT NULL
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS solicitacoes_visita (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            cpf_rf              TEXT NOT NULL,
            nome_rf             TEXT NOT NULL,
            logradouro          TEXT NOT NULL DEFAULT '',
            numero              TEXT NOT NULL DEFAULT '',
            complemento         TEXT,
            bairro              TEXT NOT NULL DEFAULT '',
            referencia          TEXT,
            zona                TEXT NOT NULL DEFAULT 'Urbana',
            motivo              TEXT NOT NULL,
            data_realizada      TEXT,
            status              TEXT NOT NULL DEFAULT 'Pendente',
            solicitante_id      INTEGER NOT NULL REFERENCES usuarios(id),
            responsavel_id      INTEGER REFERENCES usuarios(id),
            observacoes         TEXT,
            motivo_cancelamento TEXT,
            anexo_url           TEXT,
            anexo_nome          TEXT,
            atendimento_id      INTEGER,
            tipo_competencia    TEXT NOT NULL DEFAULT 'cadastral',
            motivo_encaminhamento TEXT,
            parecer_social      TEXT,
            atribuido_para      INTEGER REFERENCES usuarios(id),
            data_encaminhamento TEXT,
            criado_em           TEXT NOT NULL,
            atualizado_em       TEXT NOT NULL,
            parecer_tecnico_txt TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS visita_contadores (
            ano             INTEGER PRIMARY KEY,
            ultimo_numero   INTEGER NOT NULL DEFAULT 0
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS visita_fotos (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            solicitacao_id  INTEGER NOT NULL REFERENCES solicitacoes_visita(id) ON DELETE CASCADE,
            url             TEXT NOT NULL,
            nome_arquivo    TEXT NOT NULL,
            criado_em       TEXT NOT NULL
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS documentos_editaveis (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            titulo                  TEXT NOT NULL,
            tipo                    TEXT NOT NULL DEFAULT 'memorando',
            conteudo_html           TEXT NOT NULL,
            atendimento_id          INTEGER,
            visita_id               INTEGER,
            cpf_rf                  TEXT,
            nome_rf                 TEXT,
            criador_id              INTEGER REFERENCES usuarios(id),
            criado_em               TEXT NOT NULL,
            atualizado_em           TEXT NOT NULL
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS arquivos_anexos (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            caminho_relativo        TEXT UNIQUE NOT NULL,
            nome_arquivo            TEXT NOT NULL,
            mime_type               TEXT NOT NULL,
            conteudo_base64         TEXT NOT NULL,
            tamanho_bytes           INTEGER NOT NULL,
            criado_em               TEXT NOT NULL
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS notificacoes_usuario (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id      INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            titulo          TEXT NOT NULL,
            mensagem        TEXT NOT NULL,
            link            TEXT,
            tipo            TEXT NOT NULL DEFAULT 'visita_concluida',
            lida            INTEGER NOT NULL DEFAULT 0,
            criado_em       TEXT NOT NULL
        )''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_notificacoes_usuario_uid ON notificacoes_usuario(usuario_id)''')

        # Tabela oficial da Folha de Pagamento do Bolsa Família (PBF / SIBEC)
        c.execute('''CREATE TABLE IF NOT EXISTS beneficiarios_pbf (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            cpf                 TEXT UNIQUE NOT NULL,
            codigo_familiar     TEXT,
            nis                 TEXT,
            nome_rf             TEXT NOT NULL,
            endereco            TEXT,
            bairro              TEXT,
            cep                 TEXT,
            telefone            TEXT,
            renda_per_capita    TEXT,
            qtd_membros         INTEGER,
            valor_beneficio     TEXT,
            situacao_beneficio  TEXT,
            competencia_folha   TEXT,
            criado_em           TEXT NOT NULL,
            atualizado_em       TEXT NOT NULL
        )''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_beneficiarios_pbf_cpf ON beneficiarios_pbf(cpf)''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_beneficiarios_pbf_codfam ON beneficiarios_pbf(codigo_familiar)''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_beneficiarios_pbf_nome ON beneficiarios_pbf(nome_rf)''')
        for col_sql in [
            "ALTER TABLE usuarios ADD COLUMN unidade TEXT DEFAULT 'Tomé-Açu (Sede)'",
            "ALTER TABLE usuarios ADD COLUMN trocar_senha INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE usuarios ADD COLUMN email TEXT",
            "ALTER TABLE usuarios ADD COLUMN telefone TEXT",
            "ALTER TABLE usuarios ADD COLUMN tentativas_login INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE usuarios ADD COLUMN bloqueado_ate TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN numero_vd TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN parecer_as_url TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN parecer_as_nome TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN parecer_tecnico_txt TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN telefone1 TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN telefone2 TEXT",
            "ALTER TABLE atendimentos ADD COLUMN orgao_encaminhador TEXT",
            "ALTER TABLE atendimentos ADD COLUMN orgao_outro TEXT",
            "ALTER TABLE atendimentos ADD COLUMN numero_oficio TEXT",
            "ALTER TABLE atendimentos ADD COLUMN data_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN servidor_encaminhador TEXT",
            "ALTER TABLE atendimentos ADD COLUMN motivo_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN obs_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN situacao_encaminhamento TEXT DEFAULT 'Atendido'",
            "ALTER TABLE atendimentos ADD COLUMN bairro TEXT",
            "ALTER TABLE atendimentos ADD COLUMN codigo_familiar TEXT",
            "ALTER TABLE atendimentos ADD COLUMN qtd_membros INTEGER",
            "ALTER TABLE atendimentos ADD COLUMN renda_per_capita TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN tipo_competencia TEXT DEFAULT 'cadastral'",
            "ALTER TABLE solicitacoes_visita ADD COLUMN motivo_encaminhamento TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN parecer_social TEXT",
            "ALTER TABLE solicitacoes_visita ADD COLUMN atribuido_para INTEGER",
            "ALTER TABLE solicitacoes_visita ADD COLUMN data_encaminhamento TEXT",
            "ALTER TABLE atendimentos ADD COLUMN nis TEXT",
            "ALTER TABLE atendimentos ADD COLUMN endereco TEXT",
            "ALTER TABLE atendimentos ADD COLUMN beneficiario_pbf INTEGER DEFAULT 0",
            "ALTER TABLE atendimentos ADD COLUMN valor_beneficio_pbf TEXT",
            "ALTER TABLE usuarios ADD COLUMN ativo INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE usuarios ADD COLUMN termo_aceito_em TEXT",
            "ALTER TABLE usuarios ADD COLUMN session_token TEXT",
            "CREATE INDEX IF NOT EXISTS idx_atendimentos_data_uid ON atendimentos(data, usuario_id)",
            "CREATE INDEX IF NOT EXISTS idx_atendimentos_cpf ON atendimentos(cpf)",
            "CREATE INDEX IF NOT EXISTS idx_atendimentos_codfam ON atendimentos(codigo_familiar)",
            "CREATE INDEX IF NOT EXISTS idx_visitas_status_criado ON solicitacoes_visita(status, criado_em)",
            "CREATE INDEX IF NOT EXISTS idx_audit_log_criado_em ON audit_log(criado_em)",
            "CREATE INDEX IF NOT EXISTS idx_audit_log_uid_acao ON audit_log(usuario_id, acao)",
        ]:
            try:
                c.execute(col_sql)
            except Exception:
                pass
        # Insere configurações padrão se não existirem
        defaults = _config_defaults()
        for chave, valor in defaults.items():
            try:
                c.execute("INSERT INTO config_relatorio (chave, valor) VALUES (?, ?)", (chave, valor))
            except Exception:
                pass
        row = _fetchone(conn, "SELECT COUNT(*) FROM usuarios WHERE login='admin'")
        count = row[0] if row else 0
        if count == 0:
            c.execute(
                "INSERT INTO usuarios (nome,login,senha,perfil,acesso_sibec,trocar_senha) VALUES (?,?,?,?,?,?)",
                ('Administrador', 'admin', generate_password_hash('admin123'), 'admin', 1, 1)
            )
        conn.commit()
        conn.close()

    try:
        _iniciar_scheduler_backup_12h()
    except Exception as ex_sch:
        app.logger.warning(f"Não foi possível iniciar o agendador de backup 12h: {ex_sch}")


import gzip as _gzip

_operator_volume_tracker = {}


def _is_fora_expediente(dt_belem=None) -> bool:
    """Verifica se o horário (Belém UTC-3) está fora do expediente padrão (Seg-Sex, 07h às 19h)."""
    if dt_belem is None:
        dt_belem = datetime.now(_TZ_BELEM)
    if dt_belem.weekday() >= 5:
        return True
    if dt_belem.hour < 7 or dt_belem.hour >= 19:
        return True
    return False


def audit(acao: str, detalhe: str = ''):
    """Registra uma ação no log de auditoria com monitoramento SAGICAD/MDS (Informes 85, 88 e 92)."""
    try:
        ip = request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip() if request else None
    except Exception:
        ip = None
    try:
        uid = session.get('usuario_id') if session else None
        unome = session.get('usuario_nome', '?') if session else '?'
    except Exception:
        uid = None
        unome = '?'

    agora_belem = datetime.now(_TZ_BELEM)
    detalhe_final = detalhe or ''

    # Sinaliza automaticamente operações realizadas fora do horário de expediente (Informes 85/88 SAGICAD)
    if uid and _is_fora_expediente(agora_belem) and '[FORA_EXPEDIENTE]' not in detalhe_final:
        detalhe_final = f"{detalhe_final} [FORA_EXPEDIENTE]".strip()

    try:
        conn = get_db()
        _exec(conn,
            "INSERT INTO audit_log (usuario_id,usuario_nome,acao,detalhe,ip,criado_em) VALUES (?,?,?,?,?,?)",
            (
                uid,
                unome,
                acao, detalhe_final,
                ip,
                agora_belem.isoformat(),
            ),
        )

        # Monitoramento automático de volumes atípicos de consulta por operador (Informes 85 e 88 SAGICAD)
        if uid and acao in ('CONSULTA_CPF_AUTOCOMPLETE', 'CONSULTA_HISTORICO_FAMILIAR', 'BUSCA_DASHBOARD'):
            import time as _t_mod
            ts_now = _t_mod.time()
            hist = [t for t in _operator_volume_tracker.get(uid, []) if ts_now - t < 300]
            hist.append(ts_now)
            _operator_volume_tracker[uid] = hist
            if len(hist) == 25:
                _exec(conn,
                    "INSERT INTO audit_log (usuario_id,usuario_nome,acao,detalhe,ip,criado_em) VALUES (?,?,?,?,?,?)",
                    (
                        uid,
                        unome,
                        'ALERTA_SAGICAD_VOLUME_ATIPICO',
                        f"Operador realizou 25+ consultas em menos de 5 minutos (Informe 85/88 SAGICAD) [ALERTA_CRITICO]",
                        ip,
                        agora_belem.isoformat(),
                    ),
                )

        conn.commit()
        conn.close()
    except Exception as e:
        app.logger.warning(f"[AUDIT] Erro ao registrar log ({acao}): {e}")


# ---------------------------------------------------------------------------
# Autenticação, Sessão Segura, Cabeçalhos HTTP e Compressão GZIP
# ---------------------------------------------------------------------------

def _requer_login():
    return 'usuario_id' not in session


@app.route('/healthz')
def healthz():
    """Endpoint ultraleve de verificação de saúde para o Render (evita timeout de healthcheck)."""
    return jsonify({"status": "ok", "db": "pg" if _is_pg() else "sqlite"}), 200


@app.before_request
def _verificar_inatividade_sessao():
    """Encerra a sessão por inatividade (45 min), valida proteção contra CSRF (OWASP), verifica suspensão cautelar (Informe 92) e Termo LGPD/SAGICAD."""
    try:
        if request.endpoint in ('static', 'healthz'):
            return

        # ── Proteção Defesa em Profundidade contra CSRF (OWASP Cheat Sheet) ──
        if request.method in ('POST', 'PUT', 'DELETE', 'PATCH') and not request.path.startswith('/api/v1/'):
            import urllib.parse as _urlparse_csrf
            sec_fetch_site = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
            if sec_fetch_site == 'cross-site':
                audit('ALERTA_CSRF_BLOQUEADO', f"rota={request.path} motivo=sec_fetch_site_cross_site")
                abort(403)

            host_atual = (request.host or '').split(':')[0].strip().lower()
            origin_hdr = (request.headers.get('Origin') or '').strip()
            referer_hdr = (request.headers.get('Referer') or '').strip()

            if origin_hdr and origin_hdr.lower() != 'null':
                origin_host = (_urlparse_csrf.urlparse(origin_hdr).hostname or '').strip().lower()
                if origin_host and host_atual and origin_host != host_atual:
                    audit('ALERTA_CSRF_BLOQUEADO', f"rota={request.path} origin={origin_hdr} host={host_atual}")
                    abort(403)
            elif referer_hdr:
                ref_host = (_urlparse_csrf.urlparse(referer_hdr).hostname or '').strip().lower()
                if ref_host and host_atual and ref_host != host_atual:
                    audit('ALERTA_CSRF_BLOQUEADO', f"rota={request.path} referer={referer_hdr} host={host_atual}")
                    abort(403)

            # Se houver token CSRF enviado no formulário ou cabeçalho, exige correspondência criptográfica com a sessão
            if 'usuario_id' in session and session.get('csrf_token'):
                tok_enviado = (
                    request.form.get('csrf_token')
                    or request.headers.get('X-CSRF-Token')
                    or ''
                ).strip()
                if tok_enviado and not hmac.compare_digest(tok_enviado, str(session.get('csrf_token'))):
                    audit('ALERTA_CSRF_BLOQUEADO', f"rota={request.path} motivo=csrf_token_invalido")
                    abort(403)

        if 'usuario_id' in session:
            agora = datetime.now(_TZ_BELEM).timestamp()
            ultimo_acesso = session.get('_last_active')
            if ultimo_acesso:
                try:
                    ultimo_acesso = float(ultimo_acesso)
                    if (agora - ultimo_acesso) > (45 * 60):
                        uid = session.get('usuario_id')
                        session.clear()
                        audit('SESSAO_EXPIRADA', f"usuario_id={uid} motivo=inatividade_45min")
                        flash('Sua sessão expirou por inatividade para sua segurança. Faça login novamente.', 'aviso')
                        return redirect(url_for('login'))
                except (ValueError, TypeError):
                    pass
            session['_last_active'] = agora

            # Verificação de Bloqueio Cautelar / Sessão Única / Revogação pós-Logout (a cada 15s ou em ações POST)
            last_sec = session.get('_last_sec_check', 0)
            if request.method in ('POST', 'PUT', 'DELETE', 'PATCH') or (agora - float(last_sec or 0)) > 15:
                session['_last_sec_check'] = agora
                conn = get_db()
                u_db = _fetchone(conn, "SELECT ativo, session_token, termo_aceito_em FROM usuarios WHERE id=?", (session['usuario_id'],))
                conn.close()
                if not u_db or u_db.get('ativo', 1) == 0:
                    uid = session.get('usuario_id')
                    session.clear()
                    audit('SESSAO_ENCERRADA_CAUTELAR', f"usuario_id={uid} motivo=perfil_suspenso_inativo")
                    flash('Seu perfil foi suspenso cautelarmente pela Administração. Contate a Coordenação do Cadastro Único.', 'erro')
                    return redirect(url_for('login'))
                db_tok = u_db.get('session_token')
                sess_tok = session.get('session_token')
                if sess_tok and db_tok != sess_tok:
                    uid = session.get('usuario_id')
                    session.clear()
                    audit('SESSAO_ENCERRADA_REVOGADA', f"usuario_id={uid} motivo=logout_ou_novo_login_outro_dispositivo")
                    flash('Sua sessão foi encerrada (por logout anterior ou acesso em outro dispositivo — Informe nº 92 SAGICAD). Faça login novamente.', 'aviso')
                    return redirect(url_for('login'))
                if u_db.get('termo_aceito_em'):
                    session['termo_aceito'] = True

            # Trava de troca obrigatória de senha: sessão marcada não navega para
            # nenhuma outra tela — a troca vem antes até do Termo. Endpoint
            # None (rota inexistente) cai aqui com segurança, pois None não
            # está na lista de exceções.
            if session.get('trocar_senha') and request.endpoint not in (
                'trocar_senha_obrigatorio', 'logout', 'login'
            ):
                return redirect(url_for('trocar_senha_obrigatorio'))

            # Exige assinatura do Termo de Responsabilidade e Confidencialidade (Informe 92 SAGICAD / LGPD)
            if not session.get('termo_aceito') and request.endpoint not in (
                'termo_responsabilidade', 'trocar_senha_obrigatorio', 'logout', 'login'
            ):
                return redirect(url_for('termo_responsabilidade'))
    except Exception as ex_sess:
        from werkzeug.exceptions import HTTPException
        if isinstance(ex_sess, HTTPException):
            raise ex_sess
        app.logger.warning(f"[SESSAO] Erro na verificação de inatividade: {ex_sess}")


@app.after_request
def _aplicar_protecoes_http_e_gzip(response):
    """Aplica cabeçalhos de segurança HTTP (Hardening) e compressão GZIP automática."""
    try:
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        response.headers.setdefault('Permissions-Policy', 'geolocation=(), microphone=(), camera=()')

        if request.endpoint == 'static' or request.path.startswith('/static/'):
            # Cache agressivo no Disk/Memory Cache do Google Chrome para CSS, Logos e Ícones
            response.headers['Cache-Control'] = 'public, max-age=604800, stale-while-revalidate=86400'
        elif 'usuario_id' in session and response.mimetype == 'text/html':
            response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            response.headers['Pragma'] = 'no-cache'

        # Compressão GZIP automática para respostas textuais/JSON maiores que 1 KB
        accept_enc = request.headers.get('Accept-Encoding', '')
        if (
            'gzip' in accept_enc.lower()
            and 200 <= response.status_code < 300
            and not response.direct_passthrough
            and 'Content-Encoding' not in response.headers
            and response.mimetype in ('text/html', 'text/css', 'application/javascript', 'application/json')
        ):
            data = response.get_data()
            if len(data) > 1024:
                compressed = _gzip.compress(data, compresslevel=6)
                response.set_data(compressed)
                response.headers['Content-Encoding'] = 'gzip'
                response.headers['Content-Length'] = str(len(compressed))
                response.headers['Vary'] = 'Accept-Encoding'
    except Exception:
        pass
    return response


@app.route('/')
def index():
    if _requer_login():
        return redirect(url_for('login'))
    return redirect(url_for('dashboard'))


@app.route('/tutorial')
def tutorial():
    return redirect(url_for('dashboard'))


_NOTIF_USER_CACHE = {}


@app.route('/manifest.json')
def web_app_manifest():
    """Web App Manifest para instalação como aplicativo nativo no Google Chrome (Desktop/Mobile)."""
    manifest = {
        "name": "CadÚnico 25 Anos — Sistema de Gestão SETAS",
        "short_name": "CadÚnico SETAS",
        "description": "Sistema Municipal de Gestão do Cadastro Único e Programa Bolsa Família — Tomé-Açu/PA",
        "start_url": "/dashboard",
        "display": "standalone",
        "background_color": "#F6FBF4",
        "theme_color": "#006E2D",
        "lang": "pt-BR",
        "icons": [
            {
                "src": "/static/logos/cadunico_25anos_cor.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any"
            }
        ]
    }
    resp = jsonify(manifest)
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    return resp


def _criar_notificacao(conn, usuario_id, titulo, mensagem, link="", tipo="visita_concluida"):
    """Cria um registro de notificação persistente para o usuário especificado."""
    try:
        agora = datetime.now(_TZ_BELEM).isoformat()
        _exec(conn,
            """INSERT INTO notificacoes_usuario (usuario_id, titulo, mensagem, link, tipo, lida, criado_em)
               VALUES (?, ?, ?, ?, ?, 0, ?)""",
            (usuario_id, titulo, mensagem, link, tipo, agora)
        )
        _NOTIF_USER_CACHE.pop(usuario_id, None)
    except Exception as e:
        app.logger.warning(f"[NOTIF] Erro ao criar notificacao: {e}")


@app.context_processor
def inject_notificacoes_visitas():
    if 'usuario_id' not in session:
        return {
            'notif_visitas_atrasadas': [],
            'notif_total_atrasadas': 0,
            'notif_mensagens': [],
            'notif_total_mensagens': 0,
            'notif_total_geral': 0
        }
    try:
        import time as _t
        uid = session['usuario_id']
        agora_ts = _t.time()
        cached = _NOTIF_USER_CACHE.get(uid)
        if cached and (agora_ts - cached['ts']) < 20.0:
            return cached['data']

        conn = get_db()
        perfil = session.get('perfil')
        if perfil in ('admin', 'coordenador'):
            visitas = _fetchall(conn, "SELECT * FROM solicitacoes_visita WHERE status='Pendente' ORDER BY criado_em ASC")
        elif perfil == 'assistente_social':
            visitas = _fetchall(conn, "SELECT * FROM solicitacoes_visita WHERE status='Pendente' ORDER BY criado_em ASC")
        else:
            visitas = _fetchall(conn, "SELECT * FROM solicitacoes_visita WHERE status='Pendente' AND (solicitante_id=? OR responsavel_id=?) ORDER BY criado_em ASC", (uid, uid))
        cfg = get_config()
        visitas_proc, total_atrasadas = _processar_sla_visitas(visitas, cfg)
        visitas_atrasadas = [v for v in visitas_proc if v.get('atrasada')]

        # Notificações pessoais do usuário
        notifs_db = _fetchall(conn,
            "SELECT * FROM notificacoes_usuario WHERE usuario_id=? AND lida=0 ORDER BY criado_em DESC LIMIT 15",
            (uid,)
        )
        conn.close()

        notifs_list = [dict(n) for n in notifs_db]
        total_mensagens = len(notifs_list)
        total_geral = len(visitas_atrasadas) + total_mensagens

        res_data = {
            'notif_visitas_atrasadas': visitas_atrasadas,
            'notif_total_atrasadas': len(visitas_atrasadas),
            'notif_mensagens': notifs_list,
            'notif_total_mensagens': total_mensagens,
            'notif_total_geral': total_geral,
        }
        _NOTIF_USER_CACHE[uid] = {'data': res_data, 'ts': agora_ts}
        return res_data
    except Exception:
        return {
            'notif_visitas_atrasadas': [],
            'notif_total_atrasadas': 0,
            'notif_mensagens': [],
            'notif_total_mensagens': 0,
            'notif_total_geral': 0
        }


@app.route('/notificacoes/<int:notif_id>/marcar-lida')
def marcar_notificacao_lida(notif_id):
    if _requer_login():
        return redirect(url_for('login'))
    conn = get_db()
    uid = session['usuario_id']
    notif = _fetchone(conn, "SELECT * FROM notificacoes_usuario WHERE id=? AND usuario_id=?", (notif_id, uid))
    if notif:
        _exec(conn, "UPDATE notificacoes_usuario SET lida=1 WHERE id=?", (notif_id,))
        conn.commit()
        _NOTIF_USER_CACHE.pop(uid, None)
        link = notif['link'] or url_for('dashboard')
        conn.close()
        return redirect(link)
    conn.close()
    return redirect(url_for('dashboard'))


import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart


def _enviar_email_smtp(destino, assunto, html_corpo):
    """Envia um e-mail HTML via SMTP usando as configurações cadastradas no sistema."""
    cfg = get_config()
    smtp_host = cfg.get('smtp_host', 'smtp.gmail.com').strip()
    try:
        smtp_port = int(cfg.get('smtp_port', 587))
    except (ValueError, TypeError):
        smtp_port = 587
    smtp_user = cfg.get('smtp_user', cfg.get('email_setor', 'setascadastrounico@gmail.com')).strip()
    smtp_pass = cfg.get('smtp_pass', '').strip()

    if not smtp_user or not smtp_pass:
        return False, "Configurações de e-mail (SMTP) não preenchidas no sistema."

    msg = MIMEMultipart('alternative')
    msg['Subject'] = assunto
    msg['From'] = f"Sistema CadÚnico <{smtp_user}>"
    msg['To'] = destino
    msg.attach(MIMEText(html_corpo, 'html'))

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, destino, msg.as_string())
        return True, "E-mail enviado com sucesso."
    except Exception as e:
        return False, f"Falha no envio via SMTP: {str(e)}"


def _notificar_admin_senha_incorreta(usuario, tentativas):
    """Notifica o e-mail do administrador quando um usuário erra a senha 5 ou mais vezes."""
    cfg = get_config()
    email_admin = cfg.get('email_admin_notificacao') or cfg.get('email_setor') or 'setascadastrounico@gmail.com'
    u_dict = dict(usuario)
    nome_user = u_dict.get('nome', 'Usuário')
    login_user = u_dict.get('login', 'N/A')
    horario = datetime.now(_TZ_BELEM).strftime('%d/%m/%Y às %H:%M:%S')

    assunto = f"⚠️ [Alerta CadÚnico] 5 Tentativas Incorretas de Senha - {nome_user}"
    html = f"""
    <div style="font-family: Arial, sans-serif; max-width:600px; margin:0 auto; padding:20px; border:1px solid #E2E8F0; border-radius:12px; background:#FFFFFF;">
      <div style="background:#00542A; color:#FFFFFF; padding:16px; border-radius:8px 8px 0 0; text-align:center;">
        <h2 style="margin:0; font-size:18px; color:#FFFFFF;">⚠️ Alerta de Segurança — Tentativas de Senha</h2>
        <p style="margin:4px 0 0 0; font-size:13px; opacity:0.9;">Sistema de Cadastro Único</p>
      </div>
      <div style="padding:20px; color:#1E293B; line-height:1.6;">
        <p>Olá, <strong>Administrador</strong>,</p>
        <p>O usuário <strong>{nome_user}</strong> (Login: <code>{login_user}</code>) errou a senha de acesso <strong>{tentativas} vezes seguidas</strong>.</p>
        <div style="background:#FFFBEB; border-left:4px solid #FAB614; padding:12px 16px; margin:16px 0; border-radius:4px;">
          <strong>Data/Horário:</strong> {horario}<br>
          <strong>Total de Falhas:</strong> {tentativas} tentativas incorretas
        </div>
        <p>Acesse o painel administrativo do sistema para efetuar a redefinição da senha do usuário ou orientar o seu acesso.</p>
      </div>
      <div style="border-top:1px solid #E2E8F0; padding-top:12px; text-align:center; font-size:12px; color:#64748B;">
        Sistema Oficial do Cadastro Único · Notificação Automática
      </div>
    </div>
    """
    
    sucesso, msg = _enviar_email_smtp(email_admin, assunto, html)
    audit('ALERTA_SENHA_5X', f"usuario={login_user} email_admin={email_admin} env_status={sucesso}")
    return sucesso


def _precisa_trocar_senha_por_corte(u_dict, cfg=None):
    """Decide se o usuário deve trocar a senha neste login.

    Força a troca quando a flag individual trocar_senha está ativa OU quando
    há um corte global ativo (config troca_senha_obrigatoria_desde) e a senha
    foi alterada antes desse corte (ou nunca foi registrada). As datas são
    comparadas como strings ISO no mesmo fuso (Belém), o que é seguro no
    formato gerado por datetime.now(_TZ_BELEM).isoformat().
    """
    if u_dict.get('trocar_senha'):
        return True
    if cfg is None:
        try:
            cfg = get_config()
        except Exception:
            return False
    corte = str((cfg or {}).get('troca_senha_obrigatoria_desde') or '').strip()
    if not corte:
        return False
    alterada = str(u_dict.get('senha_alterada_em') or '').strip()
    if not alterada:
        return True
    return alterada < corte


@app.route('/login', methods=['GET', 'POST'])
def login():
    erro = None
    if request.method == 'POST':
        ip_cliente = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
        if not _check_rate_limit(f"login_ip_{ip_cliente}", max_requests=15, window_seconds=300):
            audit('LOGIN_RATE_LIMIT_IP', f"ip={ip_cliente}")
            erro = "Muitas tentativas de acesso a partir deste endereço IP. Aguarde alguns minutos e tente novamente."
            return render_template('login.html', erro=erro), 429

        login_ = request.form.get('login', '').strip()
        senha = request.form.get('senha', '').strip()
        conn = get_db()
        # Assegura de forma preventiva as colunas de segurança caso a migração ainda não tenha rodado
        _assegurar_colunas_usuarios_conn(conn)
        u = _fetchone(conn, "SELECT * FROM usuarios WHERE login=?", (login_,))

        # 1. Verifica se a conta está suspensa cautelarmente (Informe nº 92 SAGICAD) ou sob bloqueio temporário
        if u:
            u_dict = dict(u)
            if u_dict.get('ativo', 1) == 0:
                conn.close()
                audit('LOGIN_CONTA_SUSPENSA', f"login={login_}")
                erro = "Esta conta encontra-se suspensa cautelarmente pela Administração (Informe nº 92 SAGICAD/MDS). Procure a Coordenação do Cadastro Único."
                return render_template('login.html', erro=erro)
            bloqueado_ate = u_dict.get('bloqueado_ate')
            if bloqueado_ate:
                try:
                    bloq_dt = datetime.fromisoformat(str(bloqueado_ate))
                    agora = datetime.now(_TZ_BELEM)
                    if agora < bloq_dt:
                        minutos_restantes = max(1, int((bloq_dt - agora).total_seconds() / 60) + 1)
                        conn.close()
                        audit('LOGIN_BLOQUEADO', f"login={login_} minutos_restantes={minutos_restantes}")
                        erro = f"Conta bloqueada temporariamente após 5 tentativas incorretas. Tente novamente em {minutos_restantes} minuto(s) ou contate o administrador."
                        return render_template('login.html', erro=erro)
                except Exception:
                    pass

        # 2. Validação da senha
        if u and check_password_hash(u['senha'], senha):
            import secrets as _sec_mod
            novo_tok = _sec_mod.token_hex(16)
            try:
                _exec(conn, "UPDATE usuarios SET tentativas_login=0, bloqueado_ate=NULL, session_token=? WHERE id=?", (novo_tok, u['id']))
                conn.commit()
            except Exception as ex_up:
                try:
                    conn.rollback()
                except Exception:
                    pass
                _assegurar_colunas_usuarios_conn(conn)
                try:
                    _exec(conn, "UPDATE usuarios SET tentativas_login=0, bloqueado_ate=NULL, session_token=? WHERE id=?", (novo_tok, u['id']))
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    try:
                        _exec(conn, "UPDATE usuarios SET tentativas_login=0 WHERE id=?", (u['id'],))
                        conn.commit()
                    except Exception:
                        pass
            conn.close()
            u_dict = dict(u)
            session.permanent = True
            agora_ts = datetime.now(_TZ_BELEM).timestamp()
            session['_last_active'] = agora_ts
            session['_last_sec_check'] = agora_ts
            session['session_token'] = novo_tok
            session['csrf_token'] = _sec_mod.token_hex(16)
            session['usuario_id'] = u['id']
            session['usuario_nome'] = u['nome']
            session['perfil'] = u['perfil']
            session['unidade'] = u.get('unidade') or 'Tomé-Açu (Sede)'
            session['acesso_sibec'] = bool(u.get('acesso_sibec'))
            session['trocar_senha'] = _precisa_trocar_senha_por_corte(u_dict)
            session['termo_aceito'] = bool(u_dict.get('termo_aceito_em'))
            audit('LOGIN', f"login={login_}")
            if session['trocar_senha']:
                return redirect(url_for('trocar_senha_obrigatorio'))
            if not session['termo_aceito']:
                return redirect(url_for('termo_responsabilidade'))
            return redirect(url_for('dashboard'))
        else:
            if u:
                u_dict = dict(u)
                novas_tentativas = (u_dict.get('tentativas_login') or 0) + 1
                if novas_tentativas >= 5:
                    bloq_ate = (datetime.now(_TZ_BELEM) + timedelta(minutes=15)).isoformat()
                    try:
                        _exec(conn, "UPDATE usuarios SET tentativas_login=?, bloqueado_ate=? WHERE id=?", (novas_tentativas, bloq_ate, u['id']))
                        conn.commit()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        _assegurar_colunas_usuarios_conn(conn)
                        try:
                            _exec(conn, "UPDATE usuarios SET tentativas_login=?, bloqueado_ate=? WHERE id=?", (novas_tentativas, bloq_ate, u['id']))
                            conn.commit()
                        except Exception:
                            pass
                    conn.close()
                    audit('CONTA_BLOQUEADA_5X', f"login={login_} tentativas={novas_tentativas} bloqueio=15min")
                    _notificar_admin_senha_incorreta(u, novas_tentativas)
                    erro = "Login ou senha incorretos. Esta conta foi bloqueada temporariamente por 15 minutos após 5 erros seguidos. O Administrador foi notificado."
                else:
                    try:
                        _exec(conn, "UPDATE usuarios SET tentativas_login=? WHERE id=?", (novas_tentativas, u['id']))
                        conn.commit()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        _assegurar_colunas_usuarios_conn(conn)
                        try:
                            _exec(conn, "UPDATE usuarios SET tentativas_login=? WHERE id=?", (novas_tentativas, u['id']))
                            conn.commit()
                        except Exception:
                            pass
                    conn.close()
                    audit('LOGIN_FALHA', f"login={login_} tentativas={novas_tentativas}")
                    erro = 'Login ou senha incorretos.'
            else:
                conn.close()
                erro = 'Login ou senha incorretos.'
    return render_template('login.html', erro=erro)


@app.route('/logout')
def logout():
    uid = session.get('usuario_id')
    if uid:
        try:
            conn = get_db()
            _exec(conn, "UPDATE usuarios SET session_token=NULL WHERE id=?", (uid,))
            conn.commit()
            conn.close()
        except Exception:
            pass
    audit('LOGOUT')
    session.clear()
    return redirect(url_for('login'))


@app.route('/trocar-senha', methods=['GET', 'POST'])
def trocar_senha_obrigatorio():
    if _requer_login():
        return redirect(url_for('login'))
    erros = []
    if request.method == 'POST':
        nova = request.form.get('nova_senha', '').strip()
        conf = request.form.get('confirmar_senha', '').strip()
        valida, msg_erro = _validar_senha_forte(nova)
        if not valida:
            erros.append(msg_erro)
        if nova != conf:
            erros.append('As senhas não coincidem.')
        if not erros:
            conn = get_db()
            _assegurar_colunas_usuarios_conn(conn)
            agora_iso = datetime.now(_TZ_BELEM).isoformat()
            _exec(conn,
                "UPDATE usuarios SET senha=?, trocar_senha=0, senha_alterada_em=? WHERE id=?",
                (generate_password_hash(nova), agora_iso, session['usuario_id'])
            )
            conn.commit()
            conn.close()
            session['trocar_senha'] = False
            audit('TROCA_SENHA', 'senha alterada por obrigação no primeiro acesso')
            flash('Senha alterada com sucesso!', 'ok')
            if not session.get('termo_aceito'):
                return redirect(url_for('termo_responsabilidade'))
            return redirect(url_for('dashboard'))
    return render_template('trocar_senha.html', erros=erros)


@app.route('/termo-responsabilidade', methods=['GET', 'POST'])
def termo_responsabilidade():
    """Aceite eletrônico do Termo de Responsabilidade e Confidencialidade (Informe nº 92 SAGICAD/MDS e LGPD)."""
    if _requer_login():
        return redirect(url_for('login'))
    erros = []
    if request.method == 'POST':
        if request.form.get('aceite_termo') != '1':
            erros.append('Você deve marcar a caixa de confirmação para assinar digitalmente o Termo.')
        else:
            agora_iso = datetime.now(_TZ_BELEM).isoformat()
            conn = get_db()
            _assegurar_colunas_usuarios_conn(conn)
            _exec(conn, "UPDATE usuarios SET termo_aceito_em=? WHERE id=?", (agora_iso, session['usuario_id']))
            conn.commit()
            conn.close()
            session['termo_aceito'] = True
            audit('ACEITE_TERMO_CONFIDENCIALIDADE', f"termo_sagicad_lgpd_assinado_em={agora_iso}")
            flash('Termo de Responsabilidade e Confidencialidade (SAGICAD/LGPD) assinado digitalmente com sucesso!', 'ok')
            return redirect(url_for('dashboard'))
    return render_template('termo_responsabilidade.html', erros=erros)


# ---------------------------------------------------------------------------
# Recuperação de senha (token + WhatsApp / e-mail)
# ---------------------------------------------------------------------------

import secrets

# Armazena tokens em memória: {token: {'usuario_id': int, 'expira': datetime}}
_tokens_recuperacao: dict = {}

TOKEN_VALIDADE_MIN = 30  # minutos


def _gerar_token_recuperacao(usuario_id: int) -> str:
    token = secrets.token_urlsafe(32)
    _tokens_recuperacao[token] = {
        'usuario_id': usuario_id,
        'expira': datetime.now() + timedelta(minutes=TOKEN_VALIDADE_MIN),
    }
    return token


def _validar_token(token: str):
    """Retorna usuario_id se token válido, None caso contrário."""
    dado = _tokens_recuperacao.get(token)
    if not dado:
        return None
    if datetime.now() > dado['expira']:
        _tokens_recuperacao.pop(token, None)
        return None
    return dado['usuario_id']


# ---------------------------------------------------------------------------
# Meu Perfil — dados pessoais + estatísticas
# ---------------------------------------------------------------------------

@app.route('/meu-perfil', methods=['GET', 'POST'])
def meu_perfil():
    if _requer_login():
        return redirect(url_for('login'))

    uid = session['usuario_id']
    conn = get_db()
    u = _fetchone(conn, "SELECT * FROM usuarios WHERE id=?", (uid,))
    erros = []
    secao = request.args.get('secao', 'dados')  # 'dados' ou 'senha'

    if request.method == 'POST':
        acao = request.form.get('acao', 'dados')

        if acao == 'dados':
            nome = request.form.get('nome', '').strip()
            email = request.form.get('email', '').strip() or None
            telefone = request.form.get('telefone', '').strip() or None
            if not nome:
                erros.append('Nome obrigatório.')
            if not erros:
                _exec(conn,
                    "UPDATE usuarios SET nome=?, email=?, telefone=? WHERE id=?",
                    (nome, email, telefone, uid)
                )
                conn.commit()
                session['usuario_nome'] = nome
                audit('PERFIL_DADOS', f"nome={nome}")
                flash('Dados atualizados com sucesso!', 'ok')
                conn.close()
                return redirect(url_for('meu_perfil', secao='dados'))

        elif acao == 'senha':
            senha_atual = request.form.get('senha_atual', '').strip()
            nova = request.form.get('nova_senha', '').strip()
            conf = request.form.get('confirmar_senha', '').strip()
            if not check_password_hash(u['senha'], senha_atual):
                erros.append('Senha atual incorreta.')
            valida, msg_erro = _validar_senha_forte(nova)
            if not valida:
                erros.append(msg_erro)
            if nova != conf:
                erros.append('As senhas não coincidem.')
            if not erros:
                _exec(conn,
                    "UPDATE usuarios SET senha=?, trocar_senha=0 WHERE id=?",
                    (generate_password_hash(nova), uid)
                )
                conn.commit()
                conn.close()
                session['trocar_senha'] = False
                audit('PERFIL_SENHA', 'senha alterada pelo próprio usuário')
                flash('Senha alterada com sucesso!', 'ok')
                return redirect(url_for('meu_perfil', secao='senha'))

        # Recarrega usuário após possível commit parcial
        u = _fetchone(conn, "SELECT * FROM usuarios WHERE id=?", (uid,))
        secao = acao

    # ── Estatísticas ──────────────────────────────────────────────────────
    hoje = date.today()
    mes_atual = hoje.strftime('%Y-%m')
    ano_atual = str(hoje.year)

    total_hoje = _fetchone(conn,
        "SELECT COUNT(*) as n FROM atendimentos WHERE usuario_id=? AND data=?",
        (uid, hoje.isoformat())
    )['n']

    total_mes = _fetchone(conn,
        "SELECT COUNT(*) as n FROM atendimentos WHERE usuario_id=? AND data LIKE ?",
        (uid, mes_atual + '%')
    )['n']

    total_ano = _fetchone(conn,
        "SELECT COUNT(*) as n FROM atendimentos WHERE usuario_id=? AND data LIKE ?",
        (uid, ano_atual + '%')
    )['n']

    total_geral = _fetchone(conn,
        "SELECT COUNT(*) as n FROM atendimentos WHERE usuario_id=?", (uid,)
    )['n']

    # Atendimentos por mês nos últimos 12 meses
    if _is_pg():
        meses_rows = _fetchall(conn, """
            SELECT substring(data from 1 for 7) as mes, COUNT(*) as total
            FROM atendimentos WHERE usuario_id=%s
            AND data >= to_char(NOW() - INTERVAL '11 months', 'YYYY-MM') || '-01'
            GROUP BY mes ORDER BY mes
        """, (uid,))
    else:
        meses_rows = _fetchall(conn, """
            SELECT substr(data,1,7) as mes, COUNT(*) as total
            FROM atendimentos WHERE usuario_id=?
            AND data >= date('now','-11 months','start of month')
            GROUP BY mes ORDER BY mes
        """, (uid,))

    # Tipo mais frequente
    tipo_top = _fetchone(conn,
        f"SELECT tipos, COUNT(*) as n FROM atendimentos WHERE usuario_id={PH} AND data LIKE {PH} GROUP BY tipos ORDER BY n DESC LIMIT 1",
        (uid, mes_atual + '%'))

    # Dia com mais atendimentos no mês atual
    dia_top = _fetchone(conn,
        f"SELECT data, COUNT(*) as n FROM atendimentos WHERE usuario_id={PH} AND data LIKE {PH} GROUP BY data ORDER BY n DESC LIMIT 1",
        (uid, mes_atual + '%'))

    # Média diária no mês (dias com ao menos 1 atendimento)
    dias_trabalhados = _fetchone(conn,
        f"SELECT COUNT(DISTINCT data) as n FROM atendimentos WHERE usuario_id={PH} AND data LIKE {PH}",
        (uid, mes_atual + '%'))['n']

    media_dia = round(total_mes / dias_trabalhados, 1) if dias_trabalhados else 0

    # Histórico mensal completo (para tabela)
    if _is_pg():
        historico = _fetchall(conn, """
            SELECT substring(data from 1 for 7) as mes, COUNT(*) as total
            FROM atendimentos WHERE usuario_id=%s
            GROUP BY mes ORDER BY mes DESC LIMIT 24
        """, (uid,))
    else:
        historico = _fetchall(conn, """
            SELECT substr(data,1,7) as mes, COUNT(*) as total
            FROM atendimentos WHERE usuario_id=?
            GROUP BY mes ORDER BY mes DESC LIMIT 24
        """, (uid,))

    conn.close()

    # Nomes dos meses para o gráfico
    MESES_ABREV = ['Jan','Fev','Mar','Abr','Mai','Jun','Jul','Ago','Set','Out','Nov','Dez']
    grafico_labels = []
    grafico_valores = []
    for row in meses_rows:
        try:
            dt = datetime.strptime(row['mes'] + '-01', '%Y-%m-%d')
            grafico_labels.append(MESES_ABREV[dt.month - 1] + '/' + str(dt.year)[2:])
        except Exception:
            grafico_labels.append(row['mes'])
        grafico_valores.append(row['total'])

    return render_template(
        'meu_perfil.html',
        u=u, erros=erros, secao=secao,
        total_hoje=total_hoje,
        total_mes=total_mes,
        total_ano=total_ano,
        total_geral=total_geral,
        media_dia=media_dia,
        dias_trabalhados=dias_trabalhados,
        tipo_top=tipo_top,
        dia_top=dia_top,
        historico=historico,
        grafico_labels=grafico_labels,
        grafico_valores=grafico_valores,
        mes_nome_atual=nome_mes(mes_atual), 
        ano_atual=ano_atual,
    )


@app.route('/recuperar-senha', methods=['GET', 'POST'])
def recuperar_senha():
    """Tela onde o usuário solicita link seguro de recuperação de senha."""
    msg = None
    erro = None
    canal = None          # 'whatsapp' ou 'email'
    telefone_mascarado = None
    email_mascarado = None

    if request.method == 'POST':
        login_ = request.form.get('login', '').strip()
        canal = request.form.get('canal', 'whatsapp')
        conn = get_db()
        u = _fetchone(conn, "SELECT * FROM usuarios WHERE login=?", (login_,))
        conn.close()

        if not u:
            # Mensagem genérica para não permitir enumeração de logins válidos
            erro = 'Se o usuário informado existir no sistema, as instruções foram processadas.'
        else:
            token = _gerar_token_recuperacao(u['id'])
            link_redefinicao = url_for('redefinir_senha', token=token, _external=True)

            if canal == 'whatsapp':
                tel = u['telefone'] if u['telefone'] else None
                if not tel:
                    erro = ('Este usuário não tem telefone cadastrado no sistema. '
                            'Contate o Administrador para redefinir sua senha com uma senha provisória.')
                else:
                    raw_digits = ''.join(c for c in tel if c.isdigit())
                    if raw_digits.startswith('55') and len(raw_digits) in (12, 13):
                        raw_digits = raw_digits[2:]
                    if raw_digits.startswith('0'):
                        raw_digits = raw_digits[1:]

                    if len(raw_digits) < 10:
                        erro = ('O telefone cadastrado para este usuário é inválido (deve conter DDD + número). '
                                'Contate o Administrador para atualizar o cadastro.')
                    else:
                        telefone_mascarado = f"({raw_digits[:2]}) 9****-{raw_digits[-4:]}"
                        numero_final = f"55{raw_digits}"
                        texto_wpp = (
                            f"Olá {u['nome']}! Aqui está seu link seguro para redefinir sua senha "
                            f"do sistema CadÚnico/PBF (válido por {TOKEN_VALIDADE_MIN} min):\n{link_redefinicao}"
                        )
                        import urllib.parse
                        texto_encoded = urllib.parse.quote(texto_wpp)
                        wpp_api_url = f"https://api.whatsapp.com/send?phone={numero_final}&text={texto_encoded}"
                        wpp_web_url = f"https://web.whatsapp.com/send?phone={numero_final}&text={texto_encoded}"
                        msg = 'whatsapp'
                        canal = wpp_api_url
                        audit('RECUPERACAO_SENHA_WPP', f"login={login_} destino={telefone_mascarado}")

            elif canal == 'email':
                eml = u['email'] if u['email'] else None
                if not eml:
                    msg = 'aviso_admin'
                    audit('RECUPERACAO_SENHA_SEM_EMAIL', f"login={login_}")
                else:
                    partes = eml.split('@')
                    nome_eml = partes[0][:2] + '*' * (len(partes[0]) - 2)
                    email_mascarado = nome_eml + '@' + (partes[1] if len(partes) > 1 else '***')

                    assunto = "🔐 [Segurança CadÚnico] Link para Redefinição de Senha"
                    html_corpo = f"""
                    <div style="font-family: Arial, sans-serif; max-width:580px; margin:0 auto; padding:20px; border:1px solid #CBD5E1; border-radius:12px; background:#FFFFFF;">
                      <div style="background:#00542A; color:#FFFFFF; padding:16px; border-radius:8px 8px 0 0; text-align:center;">
                        <h2 style="margin:0; font-size:18px; color:#FFFFFF;">Redefinição de Senha de Acesso</h2>
                        <p style="margin:4px 0 0 0; font-size:13px; opacity:0.9;">Sistema de Gestão do Cadastro Único</p>
                      </div>
                      <div style="padding:22px; color:#1E293B; line-height:1.6;">
                        <p>Olá, <strong>{u['nome']}</strong>,</p>
                        <p>Recebemos uma solicitação para redefinir a senha do seu usuário (<code>{login_}</code>).</p>
                        <p style="margin:20px 0; text-align:center;">
                          <a href="{link_redefinicao}" style="background:#00883A; color:#FFFFFF; padding:12px 24px; border-radius:8px; text-decoration:none; font-weight:bold; display:inline-block;">
                            Redefinir Minha Senha
                          </a>
                        </p>
                        <p style="font-size:13px; color:#64748B;">Este link é exclusivo, de uso único e expira automaticamente em <strong>{TOKEN_VALIDADE_MIN} minutos</strong>.</p>
                        <p style="font-size:12px; color:#94A3B8; margin-top:20px;">Caso não tenha solicitado esta redefinição, desconsidere esta mensagem. Sua conta permanece em total segurança.</p>
                      </div>
                    </div>
                    """
                    sucesso, env_msg = _enviar_email_smtp(eml, assunto, html_corpo)
                    if sucesso:
                        msg = 'email_enviado'
                        audit('RECUPERACAO_SENHA_EMAIL_ENVIADO', f"login={login_} destino={email_mascarado}")
                    else:
                        msg = 'aviso_admin'
                        audit('RECUPERACAO_SENHA_FALHA_SMTP', f"login={login_} erro={env_msg}")

    return render_template(
        'recuperar_senha.html',
        msg=msg, erro=erro, canal=canal,
        wpp_api_url=locals().get('wpp_api_url', canal),
        wpp_web_url=locals().get('wpp_web_url', canal),
        telefone_mascarado=telefone_mascarado,
        email_mascarado=email_mascarado,
        TOKEN_VALIDADE_MIN=TOKEN_VALIDADE_MIN,
    )


@app.route('/redefinir-senha/<token>', methods=['GET', 'POST'])
def redefinir_senha(token):
    """Tela de redefinição de senha via token temporário e de uso único."""
    uid = _validar_token(token)
    if not uid:
        flash('Link de redefinição inválido ou expirado. Por favor, solicite um novo.', 'aviso')
        return redirect(url_for('recuperar_senha'))

    erros = []
    if request.method == 'POST':
        nova = request.form.get('nova_senha', '').strip()
        conf = request.form.get('confirmar_senha', '').strip()
        valida, msg_erro = _validar_senha_forte(nova)
        if not valida:
            erros.append(msg_erro)
        if nova != conf:
            erros.append('As senhas digitadas não coincidem.')
        if not erros:
            agora_iso = datetime.now(_TZ_BELEM).isoformat()
            conn = get_db()
            try:
                _exec(conn,
                    "UPDATE usuarios SET senha=?, trocar_senha=0, tentativas_login=0, bloqueado_ate=NULL, senha_alterada_em=? WHERE id=?",
                    (generate_password_hash(nova), agora_iso, uid)
                )
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                _assegurar_colunas_usuarios_conn(conn)
                try:
                    _exec(conn,
                        "UPDATE usuarios SET senha=?, trocar_senha=0, tentativas_login=0, bloqueado_ate=NULL, senha_alterada_em=? WHERE id=?",
                        (generate_password_hash(nova), agora_iso, uid)
                    )
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    _exec(conn,
                        "UPDATE usuarios SET senha=?, trocar_senha=0, senha_alterada_em=? WHERE id=?",
                        (generate_password_hash(nova), agora_iso, uid)
                    )
                    conn.commit()
            conn.close()
            _tokens_recuperacao.pop(token, None)
            audit('REDEFINIR_SENHA_SUCESSO', f"uid={uid} via_token=1")
            flash('Senha redefinida com sucesso! Você já pode entrar com suas novas credenciais.', 'ok')
            return redirect(url_for('login'))

    return render_template('redefinir_senha.html', token=token, erros=erros)



@app.route('/dashboard')
def dashboard():
    if _requer_login():
        return redirect(url_for('login'))
    conn = get_db()
    mes_atual = date.today().strftime('%Y-%m')
    mes = request.args.get('mes', mes_atual)
    busca = request.args.get('busca', '').strip()
    pagina = max(1, int(request.args.get('pagina', 1)))
    por_pagina = 20

    params_base = [mes + '%']
    filtro_usuario = ""
    if session['perfil'] not in ('admin', 'coordenador'):
        filtro_usuario = f"AND a.usuario_id={PH}"
        params_base.append(session['usuario_id'])

    filtro_busca = ""
    if busca:
        audit('BUSCA_DASHBOARD', f"termo_mascarado={busca[:2]}***")
        filtro_busca = f"AND (a.cpf LIKE {PH} OR a.nome_rf LIKE {PH} OR a.bairro LIKE {PH})"
        params_base += [f"%{busca}%", f"%{busca}%", f"%{busca}%"]

    base_where = f"WHERE a.data LIKE {PH} {filtro_usuario} {filtro_busca}"
    total_filtrado = _fetchone(conn,
        f"SELECT COUNT(*) as n FROM atendimentos a {base_where}", params_base
    )['n']

    params_mes = [mes + '%'] + ([session['usuario_id']] if session['perfil'] not in ('admin', 'coordenador') else [])
    filtro_u2 = f"AND a.usuario_id={PH}" if session['perfil'] not in ('admin', 'coordenador') else ""
    total_mes = _fetchone(conn,
        f"SELECT COUNT(*) as n FROM atendimentos a WHERE a.data LIKE {PH} {filtro_u2}",
        params_mes
    )['n']

    offset = (pagina - 1) * por_pagina
    ats = _fetchall(conn,
        f"""SELECT a.*, u.nome AS entrevistador
            FROM atendimentos a JOIN usuarios u ON a.usuario_id=u.id
            {base_where} ORDER BY a.data DESC, a.id DESC LIMIT {PH} OFFSET {PH}""",
        params_base + [por_pagina, offset]
    )

    # Total de visitas pendentes e cálculo de atrasadas (SLA)
    cfg = get_config()
    if session['perfil'] in ('admin', 'assistente_social'):
        visitas_pendentes_list = _fetchall(conn, "SELECT * FROM solicitacoes_visita WHERE status='Pendente'")
    else:
        visitas_pendentes_list = _fetchall(conn,
            f"SELECT * FROM solicitacoes_visita WHERE status='Pendente' AND (solicitante_id={PH} OR responsavel_id={PH})",
            (session['usuario_id'], session['usuario_id'])
        )
    total_visitas_pendentes = len(visitas_pendentes_list)
    _, total_visitas_atrasadas = _processar_sla_visitas(visitas_pendentes_list, cfg)

    # Gráfico por Bairro / Comunidade para o Dashboard (Exclusivo Administrador)
    grafico_bairros = []
    if session.get('perfil') == 'admin':
        bairros_quant = {}
        rows_at = _fetchall(conn, f"SELECT bairro FROM atendimentos WHERE data LIKE {PH} AND bairro IS NOT NULL AND TRIM(bairro) != ''", (mes + '%',))
        for r in rows_at:
            b = r['bairro'].strip().title()
            bairros_quant[b] = bairros_quant.get(b, 0) + 1
        rows_v = _fetchall(conn, f"SELECT bairro FROM solicitacoes_visita WHERE criado_em LIKE {PH} AND bairro IS NOT NULL AND TRIM(bairro) != ''", (mes + '%',))
        for r in rows_v:
            b = r['bairro'].strip().title()
            bairros_quant[b] = bairros_quant.get(b, 0) + 1

        grafico_bairros = sorted(
            [{'nome': b, 'total': t} for b, t in bairros_quant.items()],
            key=lambda x: x['total'], reverse=True
        )[:8]

    conn.close()

    total_paginas = max(1, (total_filtrado + por_pagina - 1) // por_pagina)
    return render_template(
        'dashboard.html',
        atendimentos=ats,
        total_mes=total_mes,
        mes_atual=mes_atual,
        mes=mes,
        busca=busca,
        pagina=pagina,
        total_paginas=total_paginas,
        total_filtrado=total_filtrado,
        total_visitas_pendentes=total_visitas_pendentes,
        total_visitas_atrasadas=total_visitas_atrasadas,
        grafico_bairros=grafico_bairros,
    )

# ---------------------------------------------------------------------------
# Registrar / Editar / Excluir atendimentos
# ---------------------------------------------------------------------------

def _formatar_moeda_brl(val):
    """Formata qualquer string/número de renda no padrão monetário brasileiro R$ 0,00."""
    if val is None:
        return ''
    s = str(val).strip()
    if not s:
        return ''

    if s.startswith('R$ ') and ',' in s:
        return s

    s = s.replace('R$', '').replace('r$', '').strip()
    if not s:
        return ''

    if '.' in s and ',' not in s:
        partes = s.split('.')
        if len(partes) == 2 and len(partes[1]) <= 2:
            s = s.replace('.', ',')
        else:
            s = s.replace('.', '')

    partes = s.split(',')
    inteiro_str = ''.join(c for c in partes[0] if c.isdigit())
    decimal_str = ''.join(c for c in partes[1] if c.isdigit()) if len(partes) > 1 else ''

    if not inteiro_str and not decimal_str:
        return ''
    if not inteiro_str:
        inteiro_str = '0'

    if len(decimal_str) == 0:
        decimal_str = '00'
    elif len(decimal_str) == 1:
        decimal_str += '0'
    else:
        decimal_str = decimal_str[:2]

    try:
        n_int = int(inteiro_str)
        int_fmt = f"{n_int:,}".replace(',', '.')
        return f"R$ {int_fmt},{decimal_str}"
    except Exception:
        return s


def _salvar_atendimento(conn, data, cpf, nome_rf, origem, tipos, usuario_id, at_id=None,
                        bairro=None, codigo_familiar=None, qtd_membros=None, renda_per_capita=None,
                        orgao_encaminhador=None, orgao_outro=None, numero_oficio=None,
                        data_encaminhamento=None, servidor_encaminhador=None,
                        motivo_encaminhamento=None, obs_encaminhamento=None,
                        situacao_encaminhamento='Atendido'):
    """Insere ou atualiza um atendimento. Retorna lista de erros ou []."""
    erros = []
    if not data:
        erros.append('Data obrigatória.')
    if not cpf:
        erros.append('CPF obrigatório.')
    elif not validar_cpf(cpf):
        erros.append('CPF inválido — verifique os dígitos.')
    if not nome_rf:
        erros.append('Nome do RF obrigatório.')
    elif not re.match(r"^[A-Za-zÀ-ÖØ-öø-ÿ\s'\-\.]+$", nome_rf):
        erros.append('O Nome do RF deve conter apenas letras e espaços.')
    if not bairro:
        erros.append('Bairro obrigatório.')
    if not codigo_familiar:
        erros.append('Código Familiar obrigatório.')
    if not qtd_membros:
        erros.append('Quantidade de membros obrigatória.')
    if not renda_per_capita:
        erros.append('Renda per capita obrigatória.')
    if not origem:
        erros.append('Selecione a origem do atendimento.')
    if not tipos:
        erros.append('Selecione ao menos um tipo de atendimento.')
    if erros:
        return erros
    tipos_str = '|'.join(tipos)

    renda_per_capita = _formatar_moeda_brl(renda_per_capita) or None
    cpf_limpo = ''.join(c for c in (cpf or '') if c.isdigit())
    pbf_match = _fetchone(conn, f"SELECT nis, endereco, valor_beneficio FROM beneficiarios_pbf WHERE REPLACE(REPLACE(REPLACE(cpf, '.', ''), '-', ''), ' ', '') = {PH} LIMIT 1", (cpf_limpo,)) if cpf_limpo else None
    beneficiario_pbf = 1 if pbf_match else 0
    valor_pbf = pbf_match.get('valor_beneficio') if pbf_match else None
    nis_pbf = pbf_match.get('nis') if pbf_match else None
    end_pbf = pbf_match.get('endereco') if pbf_match else None

    if at_id:
        _exec(conn,
            f"""UPDATE atendimentos SET data={PH},cpf={PH},nome_rf={PH},bairro={PH},codigo_familiar={PH},qtd_membros={PH},renda_per_capita={PH},origem={PH},tipos={PH},
               orgao_encaminhador={PH},orgao_outro={PH},numero_oficio={PH},data_encaminhamento={PH},
               servidor_encaminhador={PH},motivo_encaminhamento={PH},obs_encaminhamento={PH},situacao_encaminhamento={PH},
               beneficiario_pbf={PH},valor_beneficio_pbf={PH},nis=COALESCE(nis, {PH}),endereco=COALESCE(endereco, {PH})
               WHERE id={PH}""",
            (data, cpf, nome_rf, bairro, codigo_familiar, qtd_membros, renda_per_capita, origem, tipos_str,
             orgao_encaminhador, orgao_outro, numero_oficio, data_encaminhamento,
             servidor_encaminhador, motivo_encaminhamento, obs_encaminhamento, situacao_encaminhamento,
             beneficiario_pbf, valor_pbf, nis_pbf, end_pbf,
             at_id)
        )
    else:
        try:
            _exec(conn,
                f"""INSERT INTO atendimentos (data,cpf,nome_rf,bairro,codigo_familiar,qtd_membros,renda_per_capita,origem,tipos,usuario_id,criado_em,
                   orgao_encaminhador,orgao_outro,numero_oficio,data_encaminhamento,
                   servidor_encaminhador,motivo_encaminhamento,obs_encaminhamento,situacao_encaminhamento,
                   beneficiario_pbf,valor_beneficio_pbf,nis,endereco)
                   VALUES ({PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH})""",
                (data, cpf, nome_rf, bairro, codigo_familiar, qtd_membros, renda_per_capita, origem, tipos_str, usuario_id, datetime.now(_TZ_BELEM).isoformat(),
                 orgao_encaminhador, orgao_outro, numero_oficio, data_encaminhamento,
                 servidor_encaminhador, motivo_encaminhamento, obs_encaminhamento, situacao_encaminhamento,
                 beneficiario_pbf, valor_pbf, nis_pbf, end_pbf)
            )
        except Exception as ex_ins:
            if _is_pg():
                try:
                    conn.rollback()
                    cur = conn.cursor()
                    cur.execute("SELECT setval(pg_get_serial_sequence('atendimentos', 'id'), COALESCE((SELECT MAX(id) FROM atendimentos), 1));")
                    conn.commit()
                    _exec(conn,
                        f"""INSERT INTO atendimentos (data,cpf,nome_rf,bairro,codigo_familiar,qtd_membros,renda_per_capita,origem,tipos,usuario_id,criado_em,
                           orgao_encaminhador,orgao_outro,numero_oficio,data_encaminhamento,
                           servidor_encaminhador,motivo_encaminhamento,obs_encaminhamento,situacao_encaminhamento,
                           beneficiario_pbf,valor_beneficio_pbf,nis,endereco)
                           VALUES ({PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH},{PH})""",
                        (data, cpf, nome_rf, bairro, codigo_familiar, qtd_membros, renda_per_capita, origem, tipos_str, usuario_id, datetime.now(_TZ_BELEM).isoformat(),
                         orgao_encaminhador, orgao_outro, numero_oficio, data_encaminhamento,
                         servidor_encaminhador, motivo_encaminhamento, obs_encaminhamento, situacao_encaminhamento,
                         beneficiario_pbf, valor_pbf, nis_pbf, end_pbf)
                    )
                except Exception as ex_retry:
                    erros.append(f"Erro ao salvar no banco de dados: {ex_retry}")
                    return erros
            else:
                erros.append(f"Erro ao salvar no banco de dados: {ex_ins}")
                return erros
    conn.commit()
    return []


@app.route('/registrar', methods=['GET', 'POST'])
def registrar():
    if _requer_login():
        return redirect(url_for('login'))
    if request.method == 'POST':
        data = request.form.get('data', '').strip()
        cpf = request.form.get('cpf', '').strip()
        nome_rf = request.form.get('nome_rf', '').strip()
        bairro = request.form.get('bairro', '').strip() or None
        codigo_familiar = request.form.get('codigo_familiar', '').strip() or None
        qtd_membros = request.form.get('qtd_membros', '').strip() or None
        renda_per_capita = request.form.get('renda_per_capita', '').strip() or None
        origem = request.form.get('origem', '').strip()
        tipos = request.form.getlist('tipos')
        orgao_encaminhador = request.form.get('orgao_encaminhador', '').strip() or None
        orgao_outro = request.form.get('orgao_outro', '').strip() or None
        numero_oficio = request.form.get('numero_oficio', '').strip() or None
        data_encaminhamento = request.form.get('data_encaminhamento', '').strip() or None
        servidor_encaminhador = request.form.get('servidor_encaminhador', '').strip() or None
        motivo_encaminhamento = request.form.get('motivo_encaminhamento', '').strip() or None
        obs_encaminhamento = request.form.get('obs_encaminhamento', '').strip() or None
        situacao_encaminhamento = request.form.get('situacao_encaminhamento', 'Atendido').strip() or 'Atendido'

        # Bloquear SIBEC sem acesso
        if not session.get('acesso_sibec'):
            tipos = [t for t in tipos if t not in TIPOS_SIBEC]
        conn = get_db()
        erros = _salvar_atendimento(
            conn, data, cpf, nome_rf, origem, tipos, session['usuario_id'], bairro=bairro,
            codigo_familiar=codigo_familiar, qtd_membros=qtd_membros, renda_per_capita=renda_per_capita,
            orgao_encaminhador=orgao_encaminhador, orgao_outro=orgao_outro,
            numero_oficio=numero_oficio, data_encaminhamento=data_encaminhamento,
            servidor_encaminhador=servidor_encaminhador, motivo_encaminhamento=motivo_encaminhamento,
            obs_encaminhamento=obs_encaminhamento, situacao_encaminhamento=situacao_encaminhamento
        )
        conn.close()
        if erros:
            return render_template('registrar.html', erros=erros, tipos=TIPOS_ATENDIMENTO,
                                   tipos_sibec=TIPOS_SIBEC, tipos_assistente_social=TIPOS_ASSISTENTE_SOCIAL,
                                   origens=ORIGENS, orgaos_enc=ORGAOS_ENCAMINHADORES,
                                   motivos_enc=MOTIVOS_ENCAMINHAMENTO, situacoes_enc=SITUACES_ENCAMINHAMENTO,
                                   acesso_sibec=session.get('acesso_sibec'), perfil=session.get('perfil'), form=request.form)
        audit('REGISTRAR_ATENDIMENTO', f"cpf={cpf} nome={nome_rf} cod_fam={codigo_familiar}")
        flash('Atendimento registrado com sucesso!', 'ok')
        return redirect(url_for('dashboard'))
    return render_template('registrar.html', erros=[], tipos=TIPOS_ATENDIMENTO,
                           tipos_sibec=TIPOS_SIBEC, tipos_assistente_social=TIPOS_ASSISTENTE_SOCIAL,
                           origens=ORIGENS, orgaos_enc=ORGAOS_ENCAMINHADORES,
                           motivos_enc=MOTIVOS_ENCAMINHAMENTO, situacoes_enc=SITUACES_ENCAMINHAMENTO,
                           acesso_sibec=session.get('acesso_sibec'), perfil=session.get('perfil'), form={})


@app.route('/atendimento/<int:at_id>/editar', methods=['GET', 'POST'])
def editar_atendimento(at_id):
    if _requer_login():
        return redirect(url_for('login'))
    conn = get_db()
    at = _fetchone(conn, "SELECT * FROM atendimentos WHERE id=?", (at_id,))
    if not at or (session['perfil'] != 'admin' and at['usuario_id'] != session['usuario_id']):
        conn.close()
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        data = request.form.get('data', '').strip()
        cpf = request.form.get('cpf', '').strip()
        nome_rf = request.form.get('nome_rf', '').strip()
        bairro = request.form.get('bairro', '').strip() or None
        codigo_familiar = request.form.get('codigo_familiar', '').strip() or None
        qtd_membros = request.form.get('qtd_membros', '').strip() or None
        renda_per_capita = request.form.get('renda_per_capita', '').strip() or None
        origem = request.form.get('origem', '').strip()
        tipos = request.form.getlist('tipos')
        orgao_encaminhador = request.form.get('orgao_encaminhador', '').strip() or None
        orgao_outro = request.form.get('orgao_outro', '').strip() or None
        numero_oficio = request.form.get('numero_oficio', '').strip() or None
        data_encaminhamento = request.form.get('data_encaminhamento', '').strip() or None
        servidor_encaminhador = request.form.get('servidor_encaminhador', '').strip() or None
        motivo_encaminhamento = request.form.get('motivo_encaminhamento', '').strip() or None
        obs_encaminhamento = request.form.get('obs_encaminhamento', '').strip() or None
        situacao_encaminhamento = request.form.get('situacao_encaminhamento', 'Atendido').strip() or 'Atendido'

        if not session.get('acesso_sibec'):
            tipos = [t for t in tipos if t not in TIPOS_SIBEC]
        erros = _salvar_atendimento(
            conn, data, cpf, nome_rf, origem, tipos, at['usuario_id'], at_id=at_id, bairro=bairro,
            codigo_familiar=codigo_familiar, qtd_membros=qtd_membros, renda_per_capita=renda_per_capita,
            orgao_encaminhador=orgao_encaminhador, orgao_outro=orgao_outro,
            numero_oficio=numero_oficio, data_encaminhamento=data_encaminhamento,
            servidor_encaminhador=servidor_encaminhador, motivo_encaminhamento=motivo_encaminhamento,
            obs_encaminhamento=obs_encaminhamento, situacao_encaminhamento=situacao_encaminhamento
        )
        if erros:
            conn.close()
            return render_template('editar_atendimento.html', at=at, erros=erros, tipos=TIPOS_ATENDIMENTO,
                                   tipos_sibec=TIPOS_SIBEC, tipos_assistente_social=TIPOS_ASSISTENTE_SOCIAL,
                                   origens=ORIGENS, orgaos_enc=ORGAOS_ENCAMINHADORES,
                                   motivos_enc=MOTIVOS_ENCAMINHAMENTO, situacoes_enc=SITUACES_ENCAMINHAMENTO,
                                   acesso_sibec=session.get('acesso_sibec'), perfil=session.get('perfil'), form=request.form)
        conn.close()
        audit('EDITAR_ATENDIMENTO', f"id={at_id} cpf={cpf}")
        flash('Atendimento atualizado com sucesso!', 'ok')
        return redirect(url_for('dashboard'))
    conn.close()
    return render_template('editar_atendimento.html', at=at, erros=[], tipos=TIPOS_ATENDIMENTO,
                           tipos_sibec=TIPOS_SIBEC, tipos_assistente_social=TIPOS_ASSISTENTE_SOCIAL,
                           origens=ORIGENS, orgaos_enc=ORGAOS_ENCAMINHADORES,
                           motivos_enc=MOTIVOS_ENCAMINHAMENTO, situacoes_enc=SITUACES_ENCAMINHAMENTO,
                           acesso_sibec=session.get('acesso_sibec'), perfil=session.get('perfil'), form={})


@app.route('/atendimento/<int:at_id>/excluir', methods=['POST'])
def excluir_atendimento(at_id):
    if _requer_login():
        return redirect(url_for('login'))
    conn = get_db()
    at = _fetchone(conn, "SELECT * FROM atendimentos WHERE id=?", (at_id,))
    if at and (session['perfil'] == 'admin' or at['usuario_id'] == session['usuario_id']):
        _exec(conn, "DELETE FROM atendimentos WHERE id=?", (at_id,))
        conn.commit()
        audit('EXCLUIR_ATENDIMENTO', f"id={at_id} cpf={at['cpf']} nome={at['nome_rf']}")
        flash('Atendimento excluído.', 'ok')
    conn.close()
    return redirect(url_for('dashboard'))

# ---------------------------------------------------------------------------
# Histórico por CPF
# ---------------------------------------------------------------------------

@app.route('/api/cpf/<cpf>')
def api_cpf(cpf):
    """Retorna dados da família (atendimentos e folha do Bolsa Família) para autocomplete instantâneo."""
    if _requer_login():
        return jsonify({}), 401
    if not _check_rate_limit(f"cpf_uid_{session.get('usuario_id')}", max_requests=25, window_seconds=300):
        audit('BLOQUEIO_TAXA_CONSULTA_CPF', "Operador excedeu limite de 25 consultas em 5 min (Informe 85/88 SAGICAD)")
        return jsonify({'erro': 'Limite de consultas por minuto excedido (Proteção de Integridade SAGICAD).'}), 429
    cpf_limpo = ''.join(c for c in cpf if c.isdigit())
    if not cpf_limpo:
        return jsonify({})
    conn = get_db()
    
    # 1. Busca no histórico de atendimentos anteriores
    row = _fetchone(conn,
        f"""SELECT nome_rf, bairro, codigo_familiar, qtd_membros, renda_per_capita, nis, endereco
            FROM atendimentos
            WHERE REPLACE(REPLACE(REPLACE(cpf, '.', ''), '-', ''), ' ', '') = {PH}
            ORDER BY criado_em DESC LIMIT 1""",
        (cpf_limpo,)
    )

    # 2. Busca na base oficial do Bolsa Família (beneficiarios_pbf)
    pbf_row = _fetchone(conn,
        f"""SELECT * FROM beneficiarios_pbf
            WHERE REPLACE(REPLACE(REPLACE(cpf, '.', ''), '-', ''), ' ', '') = {PH}
            LIMIT 1""",
        (cpf_limpo,)
    )
    conn.close()

    res = {
        'nome_rf': '',
        'bairro': '',
        'codigo_familiar': '',
        'qtd_membros': '',
        'renda_per_capita': '',
        'nis': '',
        'endereco': '',
        'origem_dados': None,
        'is_pbf': False,
        'pbf_dados': None
    }

    if row:
        res['nome_rf'] = row.get('nome_rf') or ''
        res['bairro'] = row.get('bairro') or ''
        res['codigo_familiar'] = row.get('codigo_familiar') or ''
        res['qtd_membros'] = str(row.get('qtd_membros') or '')
        res['renda_per_capita'] = _formatar_moeda_brl(row.get('renda_per_capita')) or (row.get('renda_per_capita') or '')
        res['nis'] = row.get('nis') or ''
        res['endereco'] = row.get('endereco') or ''
        res['origem_dados'] = 'historico'

    if pbf_row:
        res['is_pbf'] = True
        vlr_fmt = pbf_row.get('valor_beneficio') or ''
        if vlr_fmt and not vlr_fmt.startswith('R$'):
            vlr_fmt = f"R$ {vlr_fmt}"
        
        comp_fmt = pbf_row.get('competencia_folha') or ''
        if len(comp_fmt) == 6 and comp_fmt.isdigit():
            comp_fmt = f"{comp_fmt[4:6]}/{comp_fmt[0:4]}"

        res['pbf_dados'] = {
            'nis': pbf_row.get('nis') or '',
            'valor_beneficio': vlr_fmt,
            'situacao': pbf_row.get('situacao_beneficio') or 'LIBERADO',
            'competencia': comp_fmt or 'Folha PBF',
            'endereco': pbf_row.get('endereco') or '',
            'bairro': pbf_row.get('bairro') or '',
            'qtd_membros': str(pbf_row.get('qtd_membros') or ''),
            'renda_per_capita': _formatar_moeda_brl(pbf_row.get('renda_per_capita')) or (pbf_row.get('renda_per_capita') or '')
        }

        # Se a família ainda não tinha cadastro prévio ou se faltavam campos, preenche com os dados da Folha PBF
        if not res['nome_rf']:
            res['nome_rf'] = pbf_row.get('nome_rf') or ''
            res['origem_dados'] = 'folha_pbf'
        if not res['bairro']:
            res['bairro'] = pbf_row.get('bairro') or ''
        if not res['codigo_familiar']:
            res['codigo_familiar'] = pbf_row.get('codigo_familiar') or ''
        if not res['qtd_membros']:
            res['qtd_membros'] = str(pbf_row.get('qtd_membros') or '')
        if not res['renda_per_capita']:
            res['renda_per_capita'] = _formatar_moeda_brl(pbf_row.get('renda_per_capita')) or (pbf_row.get('renda_per_capita') or '')
        if not res['nis']:
            res['nis'] = pbf_row.get('nis') or ''
        if not res['endereco']:
            res['endereco'] = pbf_row.get('endereco') or ''

    if row or pbf_row:
        audit('CONSULTA_CPF_AUTOCOMPLETE', f"cpf_mascarado={_mascarar_cpf_lgpd(cpf_limpo)} is_pbf={res['is_pbf']}")
        return jsonify(res)

    return jsonify({})






@app.route('/historico-familiar')
@app.route('/historico')
def historico_familiar():
    if _requer_login():
        return redirect(url_for('login'))

    query = request.args.get('q', '').strip()
    cpf_param = request.args.get('cpf', '').strip()
    termo = query or cpf_param

    conn = get_db()
    familias_encontradas = []
    familia_selecionada = None
    atendimentos = []
    visitas = []
    pbf_info = None

    if termo:
        audit('CONSULTA_HISTORICO_FAMILIAR', f"termo_mascarado={termo[:2]}***")
        digits = ''.join(c for c in termo if c.isdigit())
        filtro_usuario = "" if session['perfil'] in ('admin', 'coordenador') else f"AND a.usuario_id={PH}"
        params_base = [session['usuario_id']] if session['perfil'] not in ('admin', 'coordenador') else []

        # 1. Se for busca exata por CPF (11 dígitos válidos) ou por Código Familiar
        if len(digits) == 11 and validar_cpf(digits):
            at_base_row = _fetchone(conn, f"SELECT * FROM atendimentos WHERE cpf={PH} ORDER BY criado_em DESC LIMIT 1", (digits,))
            if at_base_row:
                familia_selecionada = dict(at_base_row)
        
        if not familia_selecionada:
            at_base_row = _fetchone(conn, f"SELECT * FROM atendimentos WHERE codigo_familiar={PH} ORDER BY criado_em DESC LIMIT 1", (termo,))
            if not at_base_row and digits:
                at_base_row = _fetchone(conn, f"SELECT * FROM atendimentos WHERE codigo_familiar={PH} ORDER BY criado_em DESC LIMIT 1", (digits,))
            if at_base_row:
                familia_selecionada = dict(at_base_row)

        # 2. Se não achou exato por CPF/Código, faz busca por Nome / Termo no banco
        if not familia_selecionada:
            search_param = f"%{termo.lower()}%"
            rows = _fetchall(conn,
                f"""SELECT cpf, nome_rf, bairro, codigo_familiar, qtd_membros, renda_per_capita, COUNT(*) as total_atendimentos, MAX(data) as ultima_data
                    FROM atendimentos
                    WHERE (LOWER(nome_rf) LIKE {PH} OR cpf LIKE {PH} OR codigo_familiar LIKE {PH} OR LOWER(bairro) LIKE {PH})
                    GROUP BY cpf, nome_rf, bairro, codigo_familiar, qtd_membros, renda_per_capita
                    ORDER BY ultima_data DESC LIMIT 30""",
                (search_param, search_param, search_param, search_param)
            )
            familias_encontradas = [dict(r) for r in rows]
            if len(familias_encontradas) == 1:
                familia_selecionada = familias_encontradas[0]

        # 3. Se ainda não encontrou em atendimentos, busca na base do Bolsa Família
        pbf_info = None
        if not familia_selecionada and (digits or termo):
            pbf_buscado = _fetchone(conn,
                f"""SELECT * FROM beneficiarios_pbf
                    WHERE REPLACE(REPLACE(REPLACE(cpf, '.', ''), '-', ''), ' ', '') = {PH}
                       OR codigo_familiar = {PH}
                       OR LOWER(nome_rf) LIKE {PH}
                    LIMIT 1""",
                (digits or termo, digits or termo, f"%{termo.lower()}%")
            )
            if pbf_buscado:
                familia_selecionada = {
                    'cpf': pbf_buscado['cpf'],
                    'nome_rf': pbf_buscado['nome_rf'],
                    'bairro': pbf_buscado.get('bairro') or '',
                    'codigo_familiar': pbf_buscado.get('codigo_familiar') or '',
                    'qtd_membros': pbf_buscado.get('qtd_membros') or '',
                    'renda_per_capita': pbf_buscado.get('renda_per_capita') or '',
                    'total_atendimentos': 0,
                    'ultima_data': 'Ainda não atendido'
                }
                pbf_info = dict(pbf_buscado)

        # 4. Se temos uma família selecionada, carrega todos os atendimentos e visitas
        if familia_selecionada:
            cpf_alvo = familia_selecionada['cpf']
            cpf_digits = ''.join(c for c in (cpf_alvo or '') if c.isdigit())
            if not pbf_info and cpf_digits:
                pbf_row = _fetchone(conn,
                    f"SELECT * FROM beneficiarios_pbf WHERE REPLACE(REPLACE(REPLACE(cpf, '.', ''), '-', ''), ' ', '') = {PH} LIMIT 1",
                    (cpf_digits,)
                )
                if pbf_row:
                    pbf_info = dict(pbf_row)

            ats_rows = _fetchall(conn,
                f"""SELECT a.*, u.nome AS entrevistador FROM atendimentos a
                    JOIN usuarios u ON a.usuario_id=u.id
                    WHERE (a.cpf={PH} OR REPLACE(REPLACE(REPLACE(a.cpf, '.', ''), '-', ''), ' ', '')={PH}) {filtro_usuario} ORDER BY a.data DESC, a.criado_em DESC""",
                [cpf_alvo, cpf_digits] + params_base
            )
            atendimentos = [dict(a) for a in ats_rows]
            
            filtro_visita = "" if session.get('perfil') in ('admin', 'coordenador', 'assistente_social') else f"AND (v.solicitante_id={PH} OR v.responsavel_id={PH})"
            params_visita = [cpf_alvo] if session.get('perfil') in ('admin', 'coordenador', 'assistente_social') else [cpf_alvo, session['usuario_id'], session['usuario_id']]
            vis_rows = _fetchall(conn,
                f"""SELECT v.id AS id, v.cpf_rf, v.nome_rf, v.logradouro, v.numero, v.complemento, v.bairro, v.referencia, v.zona, v.motivo, v.data_realizada, v.status, v.solicitante_id, v.responsavel_id, v.observacoes, v.motivo_cancelamento, v.anexo_url, v.anexo_nome, v.atendimento_id, v.criado_em, v.atualizado_em, v.parecer_tecnico_txt, v.numero_vd, v.parecer_as_url, v.parecer_as_nome, v.telefone1, v.telefone2, u1.nome AS solicitante_nome, u2.nome AS responsavel_nome
                    FROM solicitacoes_visita v
                    LEFT JOIN usuarios u1 ON v.solicitante_id=u1.id
                    LEFT JOIN usuarios u2 ON v.responsavel_id=u2.id
                    WHERE v.cpf_rf={PH} {filtro_visita} ORDER BY v.criado_em DESC""",
                params_visita
            )
            visitas = [dict(v) for v in vis_rows]

    conn.close()

    return render_template(
        'historico_familiar.html',
        query=termo,
        familias_encontradas=familias_encontradas,
        familia=familia_selecionada,
        atendimentos=atendimentos,
        visitas=visitas,
        pbf_info=pbf_info
    )


@app.route('/cpf/<cpf>')
def historico_cpf(cpf):
    """Redireciona para o Histórico Familiar com a busca no CPF selecionado."""
    return redirect(url_for('historico_familiar', q=cpf))


# ---------------------------------------------------------------------------
# Relatório
# ---------------------------------------------------------------------------

MESES_PT = {
    1: 'Janeiro', 2: 'Fevereiro', 3: 'Março', 4: 'Abril',
    5: 'Maio', 6: 'Junho', 7: 'Julho', 8: 'Agosto',
    9: 'Setembro', 10: 'Outubro', 11: 'Novembro', 12: 'Dezembro'
}


def nome_mes(mes):
    try:
        dt = datetime.strptime(mes + '-01', '%Y-%m-%d')
        return f"{MESES_PT[dt.month]} de {dt.year}"
    except ValueError:
        return mes


def dados_relatorio(mes):
    conn = get_db()
    filtro_usuario = "" if session['perfil'] in ('admin', 'coordenador') else f"AND a.usuario_id={PH}"
    params = [mes + '%'] + ([session['usuario_id']] if session['perfil'] not in ('admin', 'coordenador') else [])
    order = "u.nome, a.data" if session['perfil'] in ('admin', 'coordenador') else "a.data"
    atendimentos = _fetchall(conn,
        f"""SELECT a.*, u.nome as entrevistador FROM atendimentos a
            JOIN usuarios u ON a.usuario_id=u.id
            WHERE a.data LIKE {PH} {filtro_usuario} ORDER BY {order}""",
        params
    )

    quant = {t: {} for t in TIPOS_ATENDIMENTO}
    origens_quant = {o: 0 for o in ORIGENS}
    entrevistadores = []
    for at in atendimentos:
        ent = at['entrevistador']
        if ent not in entrevistadores:
            entrevistadores.append(ent)
        origens_quant[at['origem']] = origens_quant.get(at['origem'], 0) + 1
        for tipo in at['tipos'].split('|'):
            if tipo in quant:
                quant[tipo][ent] = quant[tipo].get(ent, 0) + 1

    grafico_tipos = sorted(
        [{'nome': t, 'total': sum(quant[t].values())} for t in TIPOS_ATENDIMENTO if sum(quant[t].values()) > 0],
        key=lambda x: x['total'], reverse=True
    )
    grafico_origens = [{'nome': o, 'total': t} for o, t in origens_quant.items() if t > 0]
    total_geral = sum(i['total'] for i in grafico_tipos)

    # Totais por entrevistador para gráfico
    grafico_entrevistadores = sorted(
        [{'nome': e, 'total': sum(quant[t].get(e, 0) for t in TIPOS_ATENDIMENTO)} for e in entrevistadores],
        key=lambda x: x['total'], reverse=True
    )

    # Gráfico por Bairro / Comunidade (Demanda de Atendimentos e Visitas)
    bairros_quant = {}
    rows_v = _fetchall(conn, "SELECT bairro FROM solicitacoes_visita WHERE criado_em LIKE ? AND bairro IS NOT NULL AND TRIM(bairro) != ''", (mes + '%',))
    for r in rows_v:
        b = r['bairro'].strip().title()
        bairros_quant[b] = bairros_quant.get(b, 0) + 1

    grafico_bairros = sorted(
        [{'nome': b, 'total': t} for b, t in bairros_quant.items()],
        key=lambda x: x['total'], reverse=True
    )[:8]

    # Estatísticas de Encaminhamentos por Órgão e Situação
    orgaos_quant = {}
    situacoes_enc_quant = {s: 0 for s in SITUACES_ENCAMINHAMENTO}
    for at in atendimentos:
        at_dict = dict(at)
        if at_dict.get('origem') == 'Encaminhado':
            org = at_dict.get('orgao_outro') if at_dict.get('orgao_encaminhador') == 'Outro' else at_dict.get('orgao_encaminhador')
            org = org.strip() if org else 'Não especificado'
            orgaos_quant[org] = orgaos_quant.get(org, 0) + 1

            sit = at_dict.get('situacao_encaminhamento') or 'Atendido'
            situacoes_enc_quant[sit] = situacoes_enc_quant.get(sit, 0) + 1

    grafico_orgaos = sorted(
        [{'nome': o, 'total': t} for o, t in orgaos_quant.items()],
        key=lambda x: x['total'], reverse=True
    )
    grafico_situacoes_enc = [{'nome': s, 'total': t} for s, t in situacoes_enc_quant.items() if t > 0]

    # Estatísticas de Visitas Domiciliares (Realizadas vs Pendentes no Prazo vs Atrasadas)
    is_gestor = session['perfil'] in ('admin', 'coordenador')
    filtro_vis_usuario = "" if is_gestor else f"AND (sv.solicitante_id={PH} OR sv.responsavel_id={PH})"
    params_vis = [mes + '%', mes + '%'] + ([session['usuario_id'], session['usuario_id']] if not is_gestor else [])

    vis_mes = _fetchall(conn,
        f"""SELECT sv.*, u_sol.nome as solicitante_nome, u_res.nome as responsavel_nome
            FROM solicitacoes_visita sv
            LEFT JOIN usuarios u_sol ON sv.solicitante_id=u_sol.id
            LEFT JOIN usuarios u_res ON sv.responsavel_id=u_res.id
            WHERE (sv.data_realizada LIKE {PH} OR (sv.data_realizada IS NULL AND sv.criado_em LIKE {PH})) {filtro_vis_usuario}
            ORDER BY sv.data_realizada DESC, sv.criado_em DESC""",
        params_vis
    )

    cfg_vis = get_config()
    vis_mes_proc, _ = _processar_sla_visitas(vis_mes, cfg_vis)

    visitas_realizadas = [dict(v) for v in vis_mes_proc if v.get('status') in ('Realizada', 'concluida_social')]
    visitas_urbana = [v for v in visitas_realizadas if (v.get('zona') or 'Urbana') == 'Urbana']
    visitas_rural = [v for v in visitas_realizadas if (v.get('zona') or '') == 'Rural']
    pendentes_no_prazo_mes = [v for v in vis_mes_proc if v.get('status') in ('Pendente', 'encaminhada_social') and not v.get('atrasada')]
    atrasadas_mes = [v for v in vis_mes_proc if v.get('status') in ('Pendente', 'encaminhada_social') and v.get('atrasada')]

    # Panorama geral ativo de visitas (diferenciando estritamente Pendentes no Prazo de Atrasadas)
    todas_vis_rows = _fetchall(conn,
        f"SELECT sv.* FROM solicitacoes_visita sv WHERE 1=1 {filtro_vis_usuario}",
        ([session['usuario_id'], session['usuario_id']] if not is_gestor else [])
    )
    todas_vis_proc, _ = _processar_sla_visitas(todas_vis_rows, cfg_vis)
    geral_realizadas = len([v for v in todas_vis_proc if v.get('status') in ('Realizada', 'concluida_social')])
    geral_pendentes_no_prazo = len([v for v in todas_vis_proc if v.get('status') in ('Pendente', 'encaminhada_social') and not v.get('atrasada')])
    geral_atrasadas = len([v for v in todas_vis_proc if v.get('status') in ('Pendente', 'encaminhada_social') and v.get('atrasada')])

    resumo_visitas_rma = {
        'total_realizadas': len(visitas_realizadas),
        'total_realizadas_geral': geral_realizadas,
        'total_urbana': len(visitas_urbana),
        'total_rural': len(visitas_rural),
        'total_pendentes': geral_pendentes_no_prazo,
        'total_pendentes_no_prazo': geral_pendentes_no_prazo,
        'total_atrasadas': geral_atrasadas,
        'total_pendentes_mes_no_prazo': len(pendentes_no_prazo_mes),
        'total_atrasadas_mes': len(atrasadas_mes),
        'total_canceladas': len([v for v in vis_mes_proc if v.get('status') in ('Cancelada', 'Não Localizada')]),
        'visitas_realizadas_lista': visitas_realizadas,
    }

    conn.close()
    return atendimentos, quant, entrevistadores, grafico_tipos, grafico_origens, total_geral, grafico_entrevistadores, grafico_bairros, grafico_orgaos, grafico_situacoes_enc, resumo_visitas_rma


@app.route('/relatorio')
def relatorio():
    if _requer_login():
        return redirect(url_for('login'))
    mes = request.args.get('mes', date.today().strftime('%Y-%m'))
    atendimentos, quant, entrevistadores, grafico_tipos, grafico_origens, total_geral, grafico_ents, grafico_bairros, grafico_orgaos, grafico_situacoes_enc, resumo_visitas_rma = dados_relatorio(mes)
    
    conn = get_db()
    todos_usuarios = [dict(u) for u in _fetchall(conn, "SELECT id, nome, perfil, COALESCE(unidade, 'Tomé-Açu (Sede)') as unidade FROM usuarios ORDER BY nome ASC")]
    conn.close()

    return render_template('relatorio.html', quant=quant, entrevistadores=entrevistadores,
                           tipos=TIPOS_ATENDIMENTO, mes=mes, atendimentos=atendimentos,
                           mes_nome=nome_mes(mes), grafico_tipos=grafico_tipos,
                           grafico_origens=grafico_origens, total_geral=total_geral,
                           grafico_entrevistadores=grafico_ents,
                           grafico_bairros=grafico_bairros,
                           grafico_orgaos=grafico_orgaos,
                           grafico_situacoes_enc=grafico_situacoes_enc,
                           resumo_visitas_rma=resumo_visitas_rma,
                           todos_usuarios=todos_usuarios)

# ---------------------------------------------------------------------------
# Exportação Excel
# ---------------------------------------------------------------------------

def usuarios_exportacao():
    conn = get_db()
    if session['perfil'] in ('admin', 'coordenador'):
        usuarios = _fetchall(conn, "SELECT * FROM usuarios ORDER BY nome")
    else:
        usuarios = _fetchall(conn, "SELECT * FROM usuarios WHERE id=?", (session['usuario_id'],))
    conn.close()
    return usuarios


def criar_excel_relatorio(mes):
    usuarios = usuarios_exportacao()
    conn = get_db()
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    verde_escuro = "00542A"
    verde = "00883A"
    roxo = "783DB2"
    verde_claro = "E6F4EA"
    roxo_claro = "F3E8FF"
    azul_claro = "BDD7EE"
    cinza = "F8FAFC"
    branco = "FFFFFF"
    thin = Side(style='thin', color='CBD5E1')
    borda = Border(left=thin, right=thin, top=thin, bottom=thin)

    mes_titulo = nome_mes(mes).upper()

    if session['perfil'] == 'admin':
        # Separar entrevistadores por unidade
        u_tome = [u for u in usuarios if (dict(u).get('unidade') or 'Tomé-Açu (Sede)') != 'Quatro Bocas']
        u_qb = [u for u in usuarios if dict(u).get('unidade') == 'Quatro Bocas']

        # Buscar todos os atendimentos do mês
        ats_all = _fetchall(conn,
            "SELECT a.*, u.nome as entrevistador, COALESCE(u.unidade, 'Tomé-Açu (Sede)') as unidade "
            "FROM atendimentos a JOIN usuarios u ON a.usuario_id=u.id WHERE a.data LIKE ?",
            (mes + '%',)
        )

        nomes_all = [u['nome'] for u in usuarios]
        quant = {t: {n: 0 for n in nomes_all} for t in TIPOS_ATENDIMENTO}
        for at in ats_all:
            for tipo in at['tipos'].split('|'):
                if tipo in quant and at['entrevistador'] in quant[tipo]:
                    quant[tipo][at['entrevistador']] += 1

        # -------------------------------------------------------------
        # 1. ABA "Quantitativo Geral" (Consolidado Comparativo)
        # -------------------------------------------------------------
        ws_q = wb.create_sheet("Quantitativo Geral")
        ws_q.merge_cells('A1:Z1')
        ws_q['A1'] = f"QUANTITATIVO DE ATENDIMENTOS (CONSOLIDADO GERAL) - {mes_titulo}"
        ws_q['A1'].font = Font(bold=True, color=branco, size=13)
        ws_q['A1'].fill = PatternFill("solid", fgColor=verde_escuro)
        ws_q['A1'].alignment = Alignment(horizontal='center', vertical='center')
        ws_q.row_dimensions[1].height = 26

        # Linha 2: Cabeçalho das Unidades
        ws_q.cell(2, 1, "UNIDADE").fill = PatternFill("solid", fgColor=verde_escuro)
        ws_q.cell(2, 1).font = Font(bold=True, color=branco)
        ws_q.cell(2, 1).border = borda
        ws_q.cell(2, 1).alignment = Alignment(horizontal='center')

        col_idx = 2
        col_tome_subtotal = None
        if u_tome:
            start_tome = col_idx
            end_tome = start_tome + len(u_tome) - 1
            for ci in range(start_tome, end_tome + 1):
                c = ws_q.cell(2, ci)
                c.fill = PatternFill("solid", fgColor=verde)
                c.border = borda
            if start_tome < end_tome:
                ws_q.merge_cells(start_row=2, start_column=start_tome, end_row=2, end_column=end_tome)
            ws_q.cell(2, start_tome, "TOMÉ-AÇU (SEDE)").font = Font(bold=True, color=branco, size=10)
            ws_q.cell(2, start_tome).alignment = Alignment(horizontal='center')
            col_idx = end_tome + 1

            c = ws_q.cell(2, col_idx, "SUBTOTAL TOMÉ")
            c.font = Font(bold=True, color=branco)
            c.fill = PatternFill("solid", fgColor=verde_escuro)
            c.border = borda
            c.alignment = Alignment(horizontal='center')
            col_tome_subtotal = col_idx
            col_idx += 1

        col_qb_subtotal = None
        if u_qb:
            start_qb = col_idx
            end_qb = start_qb + len(u_qb) - 1
            for ci in range(start_qb, end_qb + 1):
                c = ws_q.cell(2, ci)
                c.fill = PatternFill("solid", fgColor=roxo)
                c.border = borda
            if start_qb < end_qb:
                ws_q.merge_cells(start_row=2, start_column=start_qb, end_row=2, end_column=end_qb)
            ws_q.cell(2, start_qb, "QUATRO BOCAS").font = Font(bold=True, color=branco, size=10)
            ws_q.cell(2, start_qb).alignment = Alignment(horizontal='center')
            col_idx = end_qb + 1

            c = ws_q.cell(2, col_idx, "SUBTOTAL Q. BOCAS")
            c.font = Font(bold=True, color=branco)
            c.fill = PatternFill("solid", fgColor=roxo)
            c.border = borda
            c.alignment = Alignment(horizontal='center')
            col_qb_subtotal = col_idx
            col_idx += 1

        c_gt = ws_q.cell(2, col_idx, "TOTAL GERAL")
        c_gt.font = Font(bold=True, color=branco)
        c_gt.fill = PatternFill("solid", fgColor=verde_escuro)
        c_gt.border = borda
        c_gt.alignment = Alignment(horizontal='center')
        col_grand_total = col_idx
        ws_q.row_dimensions[2].height = 20

        # Linha 3: Cabeçalho com Nome dos Entrevistadores
        ws_q.cell(3, 1, "TIPO DE ATENDIMENTO").fill = PatternFill("solid", fgColor=verde_escuro)
        ws_q.cell(3, 1).font = Font(bold=True, color=branco)
        ws_q.cell(3, 1).border = borda
        ws_q.cell(3, 1).alignment = Alignment(horizontal='center')

        tome_col_map = {}
        col_curr = 2
        if u_tome:
            for u in u_tome:
                c = ws_q.cell(3, col_curr, u['nome'])
                c.font = Font(bold=True, color=branco)
                c.fill = PatternFill("solid", fgColor=verde)
                c.border = borda
                c.alignment = Alignment(horizontal='center')
                tome_col_map[u['nome']] = col_curr
                col_curr += 1
            c = ws_q.cell(3, col_curr, "SUBTOTAL TOMÉ")
            c.font = Font(bold=True, color=branco)
            c.fill = PatternFill("solid", fgColor=verde_escuro)
            c.border = borda
            c.alignment = Alignment(horizontal='center')
            col_curr += 1

        qb_col_map = {}
        if u_qb:
            for u in u_qb:
                c = ws_q.cell(3, col_curr, u['nome'])
                c.font = Font(bold=True, color=branco)
                c.fill = PatternFill("solid", fgColor=roxo)
                c.border = borda
                c.alignment = Alignment(horizontal='center')
                qb_col_map[u['nome']] = col_curr
                col_curr += 1
            c = ws_q.cell(3, col_curr, "SUBTOTAL Q. BOCAS")
            c.font = Font(bold=True, color=branco)
            c.fill = PatternFill("solid", fgColor=roxo)
            c.border = borda
            c.alignment = Alignment(horizontal='center')
            col_curr += 1

        c = ws_q.cell(3, col_curr, "TOTAL GERAL")
        c.font = Font(bold=True, color=branco)
        c.fill = PatternFill("solid", fgColor=verde_escuro)
        c.border = borda
        c.alignment = Alignment(horizontal='center')
        ws_q.row_dimensions[3].height = 20

        # Linhas por tipo de atendimento
        for ri, tipo in enumerate(TIPOS_ATENDIMENTO, 4):
            fill = PatternFill("solid", fgColor=cinza if ri % 2 == 0 else branco)
            c = ws_q.cell(ri, 1, tipo)
            c.fill = fill
            c.border = borda

            subtotal_tome = 0
            if u_tome:
                for u in u_tome:
                    v = quant[tipo].get(u['nome'], 0)
                    subtotal_tome += v
                    cc = ws_q.cell(ri, tome_col_map[u['nome']], v)
                    cc.fill = fill
                    cc.border = borda
                    cc.alignment = Alignment(horizontal='center')
                c_st = ws_q.cell(ri, col_tome_subtotal, subtotal_tome)
                c_st.font = Font(bold=True)
                c_st.fill = PatternFill("solid", fgColor=verde_claro)
                c_st.border = borda
                c_st.alignment = Alignment(horizontal='center')

            subtotal_qb = 0
            if u_qb:
                for u in u_qb:
                    v = quant[tipo].get(u['nome'], 0)
                    subtotal_qb += v
                    cc = ws_q.cell(ri, qb_col_map[u['nome']], v)
                    cc.fill = fill
                    cc.border = borda
                    cc.alignment = Alignment(horizontal='center')
                c_sqb = ws_q.cell(ri, col_qb_subtotal, subtotal_qb)
                c_sqb.font = Font(bold=True)
                c_sqb.fill = PatternFill("solid", fgColor=roxo_claro)
                c_sqb.border = borda
                c_sqb.alignment = Alignment(horizontal='center')

            tot_linha = subtotal_tome + subtotal_qb
            ct = ws_q.cell(ri, col_grand_total, tot_linha)
            ct.font = Font(bold=True)
            ct.fill = PatternFill("solid", fgColor=azul_claro)
            ct.border = borda
            ct.alignment = Alignment(horizontal='center')

        # Linha Total Rodapé
        ri_total = len(TIPOS_ATENDIMENTO) + 4
        ws_q.cell(ri_total, 1, "TOTAL").font = Font(bold=True, color=branco)
        ws_q.cell(ri_total, 1).fill = PatternFill("solid", fgColor=verde_escuro)
        ws_q.cell(ri_total, 1).border = borda

        grand_tome = 0
        if u_tome:
            for u in u_tome:
                col_tot = sum(quant[t].get(u['nome'], 0) for t in TIPOS_ATENDIMENTO)
                grand_tome += col_tot
                cc = ws_q.cell(ri_total, tome_col_map[u['nome']], col_tot)
                cc.font = Font(bold=True, color=branco)
                cc.fill = PatternFill("solid", fgColor=verde)
                cc.border = borda
                cc.alignment = Alignment(horizontal='center')
            c_st = ws_q.cell(ri_total, col_tome_subtotal, grand_tome)
            c_st.font = Font(bold=True, color=branco)
            c_st.fill = PatternFill("solid", fgColor=verde_escuro)
            c_st.border = borda
            c_st.alignment = Alignment(horizontal='center')

        grand_qb = 0
        if u_qb:
            for u in u_qb:
                col_tot = sum(quant[t].get(u['nome'], 0) for t in TIPOS_ATENDIMENTO)
                grand_qb += col_tot
                cc = ws_q.cell(ri_total, qb_col_map[u['nome']], col_tot)
                cc.font = Font(bold=True, color=branco)
                cc.fill = PatternFill("solid", fgColor=roxo)
                cc.border = borda
                cc.alignment = Alignment(horizontal='center')
            c_sqb = ws_q.cell(ri_total, col_qb_subtotal, grand_qb)
            c_sqb.font = Font(bold=True, color=branco)
            c_sqb.fill = PatternFill("solid", fgColor=roxo)
            c_sqb.border = borda
            c_sqb.alignment = Alignment(horizontal='center')

        ct = ws_q.cell(ri_total, col_grand_total, grand_tome + grand_qb)
        ct.font = Font(bold=True, color=branco)
        ct.fill = PatternFill("solid", fgColor=verde_escuro)
        ct.border = borda
        ct.alignment = Alignment(horizontal='center')

        ws_q.column_dimensions['A'].width = 35
        for ci in range(2, col_grand_total + 1):
            ws_q.column_dimensions[get_column_letter(ci)].width = 16

        # -------------------------------------------------------------
        # Helper para criar abas exclusivas por Unidade
        # -------------------------------------------------------------
        def _criar_aba_unidade(sheet_title, titulo_banner, users_list, main_color):
            ws_u = wb.create_sheet(sheet_title)
            ws_u.merge_cells('A1:Z1')
            ws_u['A1'] = f"{titulo_banner} - {mes_titulo}"
            ws_u['A1'].font = Font(bold=True, color=branco, size=13)
            ws_u['A1'].fill = PatternFill("solid", fgColor=main_color)
            ws_u['A1'].alignment = Alignment(horizontal='center', vertical='center')
            ws_u.row_dimensions[1].height = 24

            headers = ["TIPO DE ATENDIMENTO"] + [u['nome'] for u in users_list] + ["TOTAL"]
            for ci, texto in enumerate(headers, 1):
                c = ws_u.cell(2, ci, texto)
                c.font = Font(bold=True, color=branco)
                c.fill = PatternFill("solid", fgColor=main_color)
                c.border = borda
                c.alignment = Alignment(horizontal='center')

            for ri, tipo in enumerate(TIPOS_ATENDIMENTO, 3):
                fill = PatternFill("solid", fgColor=cinza if ri % 2 == 0 else branco)
                c = ws_u.cell(ri, 1, tipo)
                c.fill = fill
                c.border = borda
                tot_l = 0
                for ci, u in enumerate(users_list, 2):
                    v = quant[tipo].get(u['nome'], 0)
                    tot_l += v
                    cc = ws_u.cell(ri, ci, v)
                    cc.fill = fill
                    cc.border = borda
                    cc.alignment = Alignment(horizontal='center')
                ct = ws_u.cell(ri, len(users_list) + 2, tot_l)
                ct.font = Font(bold=True)
                ct.fill = PatternFill("solid", fgColor=azul_claro)
                ct.border = borda
                ct.alignment = Alignment(horizontal='center')

            ri_tot = len(TIPOS_ATENDIMENTO) + 3
            ws_u.cell(ri_tot, 1, "TOTAL").font = Font(bold=True, color=branco)
            ws_u.cell(ri_tot, 1).fill = PatternFill("solid", fgColor=main_color)
            ws_u.cell(ri_tot, 1).border = borda
            tot_g = 0
            for ci, u in enumerate(users_list, 2):
                col_t = sum(quant[t].get(u['nome'], 0) for t in TIPOS_ATENDIMENTO)
                tot_g += col_t
                cc = ws_u.cell(ri_tot, ci, col_t)
                cc.font = Font(bold=True, color=branco)
                cc.fill = PatternFill("solid", fgColor=main_color)
                cc.border = borda
                cc.alignment = Alignment(horizontal='center')
            ct = ws_u.cell(ri_tot, len(users_list) + 2, tot_g)
            ct.font = Font(bold=True, color=branco)
            ct.fill = PatternFill("solid", fgColor=main_color)
            ct.border = borda
            ct.alignment = Alignment(horizontal='center')

            ws_u.column_dimensions['A'].width = 35
            for ci in range(2, len(users_list) + 3):
                ws_u.column_dimensions[get_column_letter(ci)].width = 16

        if u_tome:
            _criar_aba_unidade("Tomé-Açu (Sede)", "QUANTITATIVO - TOMÉ-AÇU (SEDE)", u_tome, verde_escuro)
        if u_qb:
            _criar_aba_unidade("Quatro Bocas", "QUANTITATIVO - POLO QUATRO BOCAS", u_qb, roxo)

        # -------------------------------------------------------------
        # Aba Origens
        # -------------------------------------------------------------
        ws_o = wb.create_sheet("Origens")
        ws_o.merge_cells('A1:C1')
        ws_o['A1'] = f"ATENDIMENTOS POR ORIGEM - {mes_titulo}"
        ws_o['A1'].font = Font(bold=True, color=branco, size=12)
        ws_o['A1'].fill = PatternFill("solid", fgColor=verde_escuro)
        ws_o['A1'].alignment = Alignment(horizontal='center')
        for ci, cab in enumerate(["ORIGEM", "TOTAL", "% DO TOTAL"], 1):
            c = ws_o.cell(2, ci, cab)
            c.font = Font(bold=True, color=branco)
            c.fill = PatternFill("solid", fgColor=verde_escuro)
            c.border = borda
            c.alignment = Alignment(horizontal='center')
        origens_totais = {o: 0 for o in ORIGENS}
        for at in ats_all:
            origens_totais[at['origem']] = origens_totais.get(at['origem'], 0) + 1
        total_or = sum(origens_totais.values()) or 1
        for ri, (origem, tot) in enumerate(origens_totais.items(), 3):
            fill = PatternFill("solid", fgColor=cinza if ri % 2 == 0 else branco)
            ws_o.cell(ri, 1, origem).fill = fill
            ws_o.cell(ri, 1).border = borda
            ws_o.cell(ri, 2, tot).fill = fill
            ws_o.cell(ri, 2).border = borda
            ws_o.cell(ri, 2).alignment = Alignment(horizontal='center')
            ws_o.cell(ri, 3, f"{tot/total_or*100:.1f}%").fill = fill
            ws_o.cell(ri, 3).border = borda
            ws_o.cell(ri, 3).alignment = Alignment(horizontal='center')
        ws_o.column_dimensions['A'].width = 28
        ws_o.column_dimensions['B'].width = 10
        ws_o.column_dimensions['C'].width = 12

    # -------------------------------------------------------------
    # Aba "RMA & Visitas Domiciliares" (Urbana e Rural)
    # -------------------------------------------------------------
    vis_excel = _fetchall(conn,
        """SELECT sv.*, u_sol.nome as solicitante_nome, u_res.nome as responsavel_nome
           FROM solicitacoes_visita sv
           LEFT JOIN usuarios u_sol ON sv.solicitante_id=u_sol.id
           LEFT JOIN usuarios u_res ON sv.responsavel_id=u_res.id
           WHERE (sv.data_realizada LIKE ? OR (sv.data_realizada IS NULL AND sv.criado_em LIKE ?))
           ORDER BY sv.data_realizada DESC, sv.criado_em DESC""",
        (mes + '%', mes + '%')
    )
    v_realizadas = [dict(v) for v in vis_excel if v['status'] == 'Realizada']
    v_urbana = [v for v in v_realizadas if (v.get('zona') or 'Urbana') == 'Urbana']
    v_rural = [v for v in v_realizadas if (v.get('zona') or '') == 'Rural']

    ws_rma = wb.create_sheet("RMA & Visitas Domiciliares")
    ws_rma.merge_cells('A1:G1')
    ws_rma['A1'] = f"REGISTRO MENSAL DE ATENDIMENTOS (RMA) & VISITAS - {mes_titulo}"
    ws_rma['A1'].font = Font(bold=True, color=branco, size=13)
    ws_rma['A1'].fill = PatternFill("solid", fgColor=verde_escuro)
    ws_rma['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws_rma.row_dimensions[1].height = 26

    # Indicadores do RMA
    ws_rma.merge_cells('A3:D3')
    ws_rma['A3'] = "INDICADORES CONSOLIDADOS PARA O RMA"
    ws_rma['A3'].font = Font(bold=True, color=branco, size=11)
    ws_rma['A3'].fill = PatternFill("solid", fgColor=verde_escuro)
    ws_rma['A3'].alignment = Alignment(horizontal='center')

    ats_mes_all = _fetchall(conn, "SELECT tipos FROM atendimentos WHERE data LIKE ?", (mes + '%',))
    cnt_escuta = sum(1 for a in ats_mes_all if "Atendimento Social (Escuta)" in a['tipos'] or "Escuta Qualificada" in a['tipos'])
    cnt_encaminh = sum(1 for a in ats_mes_all if "Encaminhamento" in a['tipos'] or "Encaminhamentos" in a['tipos'])

    indicadores_rma = [
        ("1. Atendimento Social (Escuta Qualificada / Serviço Social)", cnt_escuta),
        ("2. Visitas Domiciliares Realizadas (Total)", len(v_realizadas)),
        ("   ↳ Visitas Domiciliares Realizadas na ZONA URBANA", len(v_urbana)),
        ("   ↳ Visitas Domiciliares Realizadas na ZONA RURAL", len(v_rural)),
        ("3. Encaminhamentos / Ofícios Realizados", cnt_encaminh),
    ]

    for ri_rma, (item_rma, val_rma) in enumerate(indicadores_rma, 4):
        c_i = ws_rma.cell(ri_rma, 1, item_rma)
        ws_rma.merge_cells(start_row=ri_rma, start_column=1, end_row=ri_rma, end_column=3)
        c_i.border = borda
        c_i.font = Font(bold=True if ri_rma in (4, 5, 8) else False)
        c_v = ws_rma.cell(ri_rma, 4, val_rma)
        c_v.font = Font(bold=True)
        c_v.border = borda
        c_v.alignment = Alignment(horizontal='center')
        c_v.fill = PatternFill("solid", fgColor=verde_claro if ri_rma == 5 else branco)

    # Tabela detalhada de visitas
    r_vd_start = 11
    ws_rma.merge_cells(f'A{r_vd_start}:G{r_vd_start}')
    ws_rma[f'A{r_vd_start}'] = "RELAÇÃO DETALHADA DE VISITAS DOMICILIARES REALIZADAS NO MÊS"
    ws_rma[f'A{r_vd_start}'].font = Font(bold=True, color=branco, size=11)
    ws_rma[f'A{r_vd_start}'].fill = PatternFill("solid", fgColor=roxo)
    ws_rma[f'A{r_vd_start}'].alignment = Alignment(horizontal='center')

    vd_headers = ['Nº VD', 'DATA REALIZADA', 'CPF', 'NOME DO RESPONSÁVEL', 'ZONA', 'BAIRRO / COMUNIDADE', 'PARECER TÉCNICO / RELATÓRIO']
    for ci, h in enumerate(vd_headers, 1):
        c = ws_rma.cell(r_vd_start + 1, ci, h)
        c.font = Font(bold=True, color=branco)
        c.fill = PatternFill("solid", fgColor=roxo)
        c.border = borda
        c.alignment = Alignment(horizontal='center')

    for ri_v, v in enumerate(v_realizadas, r_vd_start + 2):
        fill = PatternFill("solid", fgColor=cinza if ri_v % 2 == 0 else branco)
        dt_v = datetime.strptime(v['data_realizada'], '%Y-%m-%d').strftime('%d/%m/%Y') if v.get('data_realizada') else '-'
        zona_v = v.get('zona') or 'Urbana'
        vals_v = [
            v.get('numero_vd') or f"#{v['id']}",
            dt_v,
            v.get('cpf_rf') or '',
            v.get('nome_rf') or '',
            zona_v,
            v.get('bairro') or '',
            v.get('parecer_tecnico_txt') or v.get('observacoes') or ''
        ]
        for ci, val in enumerate(vals_v, 1):
            c = ws_rma.cell(ri_v, ci, val)
            c.fill = fill
            c.border = borda
            if ci in (1, 2, 5):
                c.alignment = Alignment(horizontal='center')
            if ci == 7:
                c.alignment = Alignment(wrap_text=True)

    ws_rma.column_dimensions['A'].width = 16
    ws_rma.column_dimensions['B'].width = 16
    ws_rma.column_dimensions['C'].width = 16
    ws_rma.column_dimensions['D'].width = 32
    ws_rma.column_dimensions['E'].width = 14
    ws_rma.column_dimensions['F'].width = 24
    ws_rma.column_dimensions['G'].width = 50

    # -------------------------------------------------------------
    # Abas Individuais dos Entrevistadores
    # -------------------------------------------------------------
    for u in usuarios:
        unidade_u = dict(u).get('unidade') or 'Tomé-Açu (Sede)'
        ats_u = _fetchall(conn,
            "SELECT * FROM atendimentos WHERE usuario_id=? AND data LIKE ? ORDER BY data",
            (u['id'], mes + '%')
        )
        s_title = u['nome'][:24] + (" (QB)" if unidade_u == 'Quatro Bocas' else " (Sede)")
        ws = wb.create_sheet(s_title[:31])
        mes_titulo = nome_mes(mes).upper()
        ws.merge_cells('A1:F1')
        ws['A1'] = f"REGISTRO MENSAL DE ATENDIMENTOS - {mes_titulo}"
        ws['A1'].font = Font(bold=True, color=branco, size=12)
        header_color = roxo if unidade_u == 'Quatro Bocas' else verde_escuro
        ws['A1'].fill = PatternFill("solid", fgColor=header_color)
        ws['A1'].alignment = Alignment(horizontal='center', vertical='center')
        ws.row_dimensions[1].height = 22
        ws.merge_cells('A2:F2')
        ws['A2'] = f"Entrevistador(a): {u['nome']}  |  Unidade: {unidade_u}"
        ws['A2'].font = Font(bold=True, size=11)
        ws['A2'].fill = PatternFill("solid", fgColor=roxo_claro if unidade_u == 'Quatro Bocas' else verde_claro)
        ws['A2'].alignment = Alignment(horizontal='left', vertical='center')
        ws.row_dimensions[2].height = 18
        for ci, cab in enumerate(['DATA', 'CPF DO RF', 'NOME DO RF', 'ORIGEM', 'TIPOS DE ATENDIMENTO', 'TOTAL'], 1):
            c = ws.cell(3, ci, cab)
            c.font = Font(bold=True, color=branco)
            c.fill = PatternFill("solid", fgColor=header_color)
            c.border = borda
            c.alignment = Alignment(horizontal='center')
        ws.row_dimensions[3].height = 18
        for ri, at in enumerate(ats_u, 4):
            tipos_list = at['tipos'].split('|')
            fill = PatternFill("solid", fgColor=cinza if ri % 2 == 0 else branco)
            data_fmt = datetime.strptime(at['data'], '%Y-%m-%d').strftime('%d/%m/%Y')
            vals = [data_fmt, at['cpf'], at['nome_rf'], at['origem'], ', '.join(tipos_list), len(tipos_list)]
            for ci, v in enumerate(vals, 1):
                c = ws.cell(ri, ci, v)
                c.fill = fill
                c.border = borda
                if ci == 6:
                    c.alignment = Alignment(horizontal='center')
                if ci == 5:
                    c.alignment = Alignment(wrap_text=True)
        ws.column_dimensions['A'].width = 12
        ws.column_dimensions['B'].width = 16
        ws.column_dimensions['C'].width = 30
        ws.column_dimensions['D'].width = 20
        ws.column_dimensions['E'].width = 50
        ws.column_dimensions['F'].width = 8
        ws.freeze_panes = 'A4'

    conn.close()
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output

# ---------------------------------------------------------------------------
# Exportação Word / PDF (via relatorio_oficial)
# ---------------------------------------------------------------------------

def criar_word_relatorio(mes, atendimentos, quant, entrevistadores, grafico_tipos, grafico_origens, total_geral, grafico_ents=None):
    from relatorio_oficial import criar_docx_oficial
    return criar_docx_oficial(
        mes=mes,
        mes_nome=nome_mes(mes),
        atendimentos=atendimentos,
        quant=quant,
        entrevistadores=entrevistadores,
        tipos_atendimento=TIPOS_ATENDIMENTO,
        total_geral=total_geral,
        assinatura_nome=session.get('usuario_nome', 'ENTREVISTADOR'),
        assets_dir=os.path.join(BASE_DIR, 'static', 'report_assets'),
        config=get_config(),
    )


def criar_pdf_relatorio(mes, atendimentos, quant, entrevistadores, grafico_tipos, grafico_origens, total_geral, grafico_ents=None):
    from relatorio_oficial import criar_pdf_oficial
    return criar_pdf_oficial(
        mes=mes,
        mes_nome=nome_mes(mes),
        atendimentos=atendimentos,
        quant=quant,
        entrevistadores=entrevistadores,
        tipos_atendimento=TIPOS_ATENDIMENTO,
        total_geral=total_geral,
        assinatura_nome=session.get('usuario_nome', 'ENTREVISTADOR'),
        assets_dir=os.path.join(BASE_DIR, 'static', 'report_assets'),
        config=get_config(),
    )


def criar_pdf_registro(mes, atendimentos, quant=None, total_geral=0):
    from relatorio_oficial import criar_pdf_registro_detalhado
    return criar_pdf_registro_detalhado(
        mes=mes,
        mes_nome=nome_mes(mes),
        atendimentos=atendimentos,
        quant=quant,
        total_geral=total_geral,
        assinatura_nome=session.get('usuario_nome', 'ENTREVISTADOR'),
        assets_dir=os.path.join(BASE_DIR, 'static', 'report_assets'),
    )


def criar_word_registro(mes, atendimentos, quant=None, total_geral=0):
    from relatorio_oficial import criar_docx_registro_detalhado
    return criar_docx_registro_detalhado(
        mes=mes,
        mes_nome=nome_mes(mes),
        atendimentos=atendimentos,
        quant=quant,
        total_geral=total_geral,
        assinatura_nome=session.get('usuario_nome', 'ENTREVISTADOR'),
        assets_dir=os.path.join(BASE_DIR, 'static', 'report_assets'),
    )


@app.route('/exportar/planilha')
def exportar_planilha():
    if _requer_login():
        return redirect(url_for('login'))
    if session.get('perfil') not in ('admin', 'coordenador'):
        audit('ACESSO_NEGADO_EXPORTAR', "rota=/exportar/planilha")
        flash('Acesso restrito: a exportação da planilha geral de atendimentos é permitida apenas para Administradores e Coordenação.', 'erro')
        return redirect(url_for('dashboard'))
    mes = request.args.get('mes', date.today().strftime('%Y-%m'))
    audit('EXPORTAR_PLANILHA', f"mes={mes} formato=excel")
    output = criar_excel_relatorio(mes)
    return send_file(output, as_attachment=True,
                     download_name=f"Atendimentos_CadUnico_{mes}.xlsx",
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/exportar/relatorio')
def exportar_relatorio():
    if _requer_login():
        return redirect(url_for('login'))
    if session.get('perfil') not in ('admin', 'coordenador'):
        audit('ACESSO_NEGADO_EXPORTAR', "rota=/exportar/relatorio")
        flash('Acesso restrito: a exportação de relatórios gerenciais consolidados é permitida apenas para Administradores e Coordenação.', 'erro')
        return redirect(url_for('dashboard'))
    mes = request.args.get('mes', date.today().strftime('%Y-%m'))
    formato = request.args.get('formato', 'excel').lower()
    audit('EXPORTAR_RELATORIO', f"mes={mes} formato={formato}")
    atendimentos, quant, entrevistadores, grafico_tipos, grafico_origens, total_geral, grafico_ents, grafico_bairros, grafico_orgaos, grafico_situacoes_enc, resumo_visitas_rma = dados_relatorio(mes)

    if formato == 'word':
        try:
            output = criar_word_relatorio(mes, atendimentos, quant, entrevistadores,
                                          grafico_tipos, grafico_origens, total_geral)
        except RuntimeError as erro:
            return str(erro), 500
        return send_file(output, as_attachment=True,
                         download_name=f"Relatorio_CadUnico_{mes}.docx",
                         mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    if formato == 'pdf':
        try:
            output = criar_pdf_relatorio(mes, atendimentos, quant, entrevistadores,
                                         grafico_tipos, grafico_origens, total_geral)
        except RuntimeError as erro:
            return str(erro), 500
        return send_file(output, as_attachment=True,
                         download_name=f"Relatorio_CadUnico_{mes}.pdf",
                         mimetype='application/pdf')
    output = criar_excel_relatorio(mes)
    return send_file(output, as_attachment=True,
                     download_name=f"Relatorio_CadUnico_{mes}.xlsx",
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/exportar/registro')
def exportar_registro():
    if _requer_login():
        return redirect(url_for('login'))
    mes = request.args.get('mes', date.today().strftime('%Y-%m'))
    formato = request.args.get('formato', 'pdf').lower()
    modo_imprimir = (formato == 'pdf_imprimir') or (request.args.get('imprimir') == '1')
    is_gestao = session.get('perfil') in ('admin', 'coordenador')

    # Entrevistadores e Assistentes Sociais podem imprimir/baixar o Registro Detalhado em PDF (restrito aos seus próprios registros via dados_relatorio)
    if formato == 'word' and not is_gestao:
        audit('ACESSO_NEGADO_EXPORTAR', "rota=/exportar/registro formato=word")
        flash('A exportação editável em Word é restrita à Coordenação e Administração. Utilize a opção Registro Detalhado PDF para impressão.', 'aviso')
        formato = 'pdf'

    escopo = 'geral' if is_gestao else f"individual_uid_{session.get('usuario_id')}"
    audit('EXPORTAR_REGISTRO', f"mes={mes} formato={formato} escopo={escopo}")
    atendimentos, quant, entrevistadores, grafico_tipos, grafico_origens, total_geral, grafico_ents, grafico_bairros, grafico_orgaos, grafico_situacoes_enc, resumo_visitas_rma = dados_relatorio(mes)

    sufixo_nome = "" if is_gestao else f"_{session.get('usuario_nome', 'Entrevistador').replace(' ', '_')}"

    if formato == 'word' and is_gestao:
        try:
            output = criar_word_registro(mes, atendimentos, quant=quant, total_geral=total_geral)
        except RuntimeError as erro:
            return str(erro), 500
        return send_file(output, as_attachment=True,
                         download_name=f"Registro_Detalhado{sufixo_nome}_{mes}.docx",
                         mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    # default: pdf (download ou abertura direta para impressão no Chrome)
    try:
        output = criar_pdf_registro(mes, atendimentos, quant=quant, total_geral=total_geral)
    except RuntimeError as erro:
        return str(erro), 500
    return send_file(output, as_attachment=not modo_imprimir,
                     download_name=f"Registro_Detalhado{sufixo_nome}_{mes}.pdf",
                     mimetype='application/pdf')


def criar_excel_entrevistador(mes, usuario_id):
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    conn = get_db()
    u = _fetchone(conn, "SELECT * FROM usuarios WHERE id=?", (usuario_id,))
    if not u:
        conn.close()
        return None

    nome_entrevistador = u['nome']
    unidade_u = dict(u).get('unidade') or 'Tomé-Açu (Sede)'
    mes_titulo = nome_mes(mes).upper()

    wb = openpyxl.Workbook()
    
    verde_escuro = "00542A"
    verde_claro = "E6F4EA"
    branco = "FFFFFF"
    cinza = "F8FAFC"
    borda_fina = Side(style='thin', color='CBD5E1')
    borda = Border(left=borda_fina, right=borda_fina, top=borda_fina, bottom=borda_fina)

    # ABA 1: QUANTITATIVO INDIVIDUAL
    ws_q = wb.active
    ws_q.title = "Quantitativo Individual"
    ws_q.merge_cells('A1:D1')
    ws_q['A1'] = f"RELATÓRIO QUANTITATIVO INDIVIDUAL - {mes_titulo}"
    ws_q['A1'].font = Font(bold=True, color=branco, size=13)
    ws_q['A1'].fill = PatternFill("solid", fgColor=verde_escuro)
    ws_q['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws_q.row_dimensions[1].height = 26

    ws_q.merge_cells('A2:D2')
    ws_q['A2'] = f"Entrevistador(a): {nome_entrevistador}  |  Unidade: {unidade_u}"
    ws_q['A2'].font = Font(bold=True, size=11)
    ws_q['A2'].fill = PatternFill("solid", fgColor=verde_claro)
    ws_q['A2'].alignment = Alignment(horizontal='left', vertical='center')
    ws_q.row_dimensions[2].height = 20

    headers_q = ['Nº', 'TIPO DE ATENDIMENTO', 'QUANTIDADE', '% DO TOTAL']
    for ci, h in enumerate(headers_q, 1):
        c = ws_q.cell(3, ci, h)
        c.font = Font(bold=True, color=branco)
        c.fill = PatternFill("solid", fgColor=verde_escuro)
        c.border = borda
        c.alignment = Alignment(horizontal='center')
    ws_q.row_dimensions[3].height = 20

    ats_u = _fetchall(conn,
        "SELECT * FROM atendimentos WHERE usuario_id=? AND data LIKE ? ORDER BY data ASC",
        (usuario_id, mes + '%')
    )
    
    quant_dict = {t: 0 for t in TIPOS_ATENDIMENTO}
    tot_atendimentos = 0
    for at in ats_u:
        tipos_list = at['tipos'].split('|')
        for tipo in tipos_list:
            if tipo in quant_dict:
                quant_dict[tipo] += 1
                tot_atendimentos += 1

    tot_para_pct = tot_atendimentos or 1
    ri = 4
    for idx, tipo in enumerate(TIPOS_ATENDIMENTO, 1):
        v = quant_dict[tipo]
        pct = (v / tot_para_pct) * 100
        fill = PatternFill("solid", fgColor=cinza if ri % 2 == 0 else branco)
        
        c1 = ws_q.cell(ri, 1, idx)
        c1.alignment = Alignment(horizontal='center')
        c2 = ws_q.cell(ri, 2, tipo)
        c3 = ws_q.cell(ri, 3, v)
        c3.alignment = Alignment(horizontal='center')
        c4 = ws_q.cell(ri, 4, f"{pct:.1f}%")
        c4.alignment = Alignment(horizontal='center')
        
        for c in (c1, c2, c3, c4):
            c.fill = fill
            c.border = borda
        ri += 1

    # Linha Total
    ws_q.cell(ri, 1, "").border = borda
    ws_q.cell(ri, 2, "TOTAL DE ATENDIMENTOS").font = Font(bold=True)
    ws_q.cell(ri, 2).border = borda
    ws_q.cell(ri, 3, tot_atendimentos).font = Font(bold=True)
    ws_q.cell(ri, 3).alignment = Alignment(horizontal='center')
    ws_q.cell(ri, 3).border = borda
    ws_q.cell(ri, 4, "100.0%").font = Font(bold=True)
    ws_q.cell(ri, 4).alignment = Alignment(horizontal='center')
    ws_q.cell(ri, 4).border = borda

    ws_q.column_dimensions['A'].width = 6
    ws_q.column_dimensions['B'].width = 38
    ws_q.column_dimensions['C'].width = 20
    ws_q.column_dimensions['D'].width = 16

    # ABA 2: LISTAGEM DETALHADA
    ws_d = wb.create_sheet("Atendimentos Detalhados")
    ws_d.merge_cells('A1:G1')
    ws_d['A1'] = f"LISTAGEM DE ATENDIMENTOS - {nome_entrevistador.upper()} ({mes_titulo})"
    ws_d['A1'].font = Font(bold=True, color=branco, size=12)
    ws_d['A1'].fill = PatternFill("solid", fgColor=verde_escuro)
    ws_d['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws_d.row_dimensions[1].height = 22

    headers_d = ['ID', 'DATA', 'CPF DO RF', 'NOME DO RF', 'ORIGEM', 'TIPOS DE ATENDIMENTO', 'SITUAÇÃO']
    for ci, h in enumerate(headers_d, 1):
        c = ws_d.cell(2, ci, h)
        c.font = Font(bold=True, color=branco)
        c.fill = PatternFill("solid", fgColor=verde_escuro)
        c.border = borda
        c.alignment = Alignment(horizontal='center')

    for r_idx, at in enumerate(ats_u, 3):
        fill = PatternFill("solid", fgColor=cinza if r_idx % 2 == 0 else branco)
        data_fmt = datetime.strptime(at['data'], '%Y-%m-%d').strftime('%d/%m/%Y') if at['data'] else '—'
        vals = [
            at['id'], data_fmt, at['cpf'], at['nome_rf'],
            at['origem'], at['tipos'].replace('|', ', '),
            at.get('situacao_encaminhamento') or 'Atendido'
        ]
        for ci, v in enumerate(vals, 1):
            c = ws_d.cell(r_idx, ci, v)
            c.fill = fill
            c.border = borda
            if ci in (1, 2, 3, 5, 7):
                c.alignment = Alignment(horizontal='center')

    ws_d.column_dimensions['A'].width = 8
    ws_d.column_dimensions['B'].width = 14
    ws_d.column_dimensions['C'].width = 16
    ws_d.column_dimensions['D'].width = 30
    ws_d.column_dimensions['E'].width = 22
    ws_d.column_dimensions['F'].width = 45
    ws_d.column_dimensions['G'].width = 16

    conn.close()

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output


@app.route('/exportar/entrevistador')
def exportar_entrevistador():
    if _requer_login():
        return redirect(url_for('login'))
    
    usuario_id = request.args.get('usuario_id', type=int)
    mes = request.args.get('mes', date.today().strftime('%Y-%m'))
    formato = request.args.get('formato', 'excel').lower()

    if not usuario_id:
        flash('Por favor, selecione um entrevistador para exportação.', 'erro')
        return redirect(url_for('relatorio', mes=mes))

    conn = get_db()
    u = _fetchone(conn, "SELECT * FROM usuarios WHERE id=?", (usuario_id,))
    if not u:
        conn.close()
        flash('Entrevistador não encontrado.', 'erro')
        return redirect(url_for('relatorio', mes=mes))

    nome_entrevistador = u['nome']

    if session.get('perfil') not in ('admin', 'coordenador') and session['usuario_id'] != usuario_id:
        conn.close()
        audit('ACESSO_NEGADO_EXPORTAR_ENTREVISTADOR', f"usuario_alvo={usuario_id}")
        flash('Acesso permitido apenas para seus próprios dados ou Coordenação/Administrador.', 'erro')
        return redirect(url_for('relatorio', mes=mes))

    audit('EXPORTAR_ENTREVISTADOR', f"usuario_id={usuario_id} mes={mes} formato={formato}")

    ats_u = _fetchall(conn,
        "SELECT a.id AS id, a.data, a.cpf, a.nome_rf, a.bairro, a.codigo_familiar, a.qtd_membros, a.renda_per_capita, a.origem, a.tipos, a.usuario_id, a.criado_em, a.orgao_encaminhador, a.orgao_outro, a.numero_oficio, a.data_encaminhamento, a.servidor_encaminhador, a.motivo_encaminhamento, a.obs_encaminhamento, a.situacao_encaminhamento, u.nome AS entrevistador FROM atendimentos a JOIN usuarios u ON a.usuario_id=u.id WHERE a.usuario_id=? AND a.data LIKE ? ORDER BY a.data ASC",
        (usuario_id, mes + '%')
    )
    conn.close()

    ats_dict_list = [dict(at) for at in ats_u]

    quant_ent = {t: {nome_entrevistador: 0} for t in TIPOS_ATENDIMENTO}
    tot_geral = 0
    for at in ats_dict_list:
        for t in at['tipos'].split('|'):
            if t in quant_ent:
                quant_ent[t][nome_entrevistador] += 1
                tot_geral += 1

    if formato == 'excel':
        output = criar_excel_entrevistador(mes, usuario_id)
        if not output:
            flash('Erro ao gerar planilha do entrevistador.', 'erro')
            return redirect(url_for('relatorio', mes=mes))
        fn = f"Quantitativo_{nome_entrevistador.replace(' ', '_')}_{mes}.xlsx"
        return send_file(output, as_attachment=True, download_name=fn,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    elif formato == 'word':
        try:
            from relatorio_oficial import criar_docx_oficial
            output = criar_docx_oficial(
                mes=mes,
                mes_nome=nome_mes(mes),
                atendimentos=ats_dict_list,
                quant=quant_ent,
                entrevistadores=[dict(u)],
                tipos_atendimento=TIPOS_ATENDIMENTO,
                total_geral=tot_geral,
                assinatura_nome=nome_entrevistador,
                assets_dir=os.path.join(BASE_DIR, 'static', 'report_assets'),
                config=get_config()
            )
            fn = f"Relatorio_Quantitativo_{nome_entrevistador.replace(' ', '_')}_{mes}.docx"
            return send_file(output, as_attachment=True, download_name=fn,
                             mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
        except Exception as e:
            flash(f"Erro ao gerar Word: {str(e)}", "erro")
            return redirect(url_for('relatorio', mes=mes))

    elif formato == 'pdf':
        try:
            from relatorio_oficial import criar_pdf_oficial
            output = criar_pdf_oficial(
                mes=mes,
                mes_nome=nome_mes(mes),
                atendimentos=ats_dict_list,
                quant=quant_ent,
                entrevistadores=[dict(u)],
                tipos_atendimento=TIPOS_ATENDIMENTO,
                total_geral=tot_geral,
                assinatura_nome=nome_entrevistador,
                assets_dir=os.path.join(BASE_DIR, 'static', 'report_assets'),
                config=get_config()
            )
            fn = f"Relatorio_Quantitativo_{nome_entrevistador.replace(' ', '_')}_{mes}.pdf"
            return send_file(output, as_attachment=True, download_name=fn, mimetype='application/pdf')
        except Exception as e:
            flash(f"Erro ao gerar PDF: {str(e)}", "erro")
            return redirect(url_for('relatorio', mes=mes))

    elif formato == 'registro_pdf':
        try:
            from relatorio_oficial import criar_pdf_registro_detalhado
            output = criar_pdf_registro_detalhado(
                mes=mes,
                mes_nome=nome_mes(mes),
                atendimentos=ats_dict_list,
                quant=quant_ent,
                total_geral=tot_geral,
                assinatura_nome=nome_entrevistador,
                assets_dir=os.path.join(BASE_DIR, 'static', 'report_assets'),
            )
            fn = f"Registro_Detalhado_{nome_entrevistador.replace(' ', '_')}_{mes}.pdf"
            return send_file(output, as_attachment=False, download_name=fn, mimetype='application/pdf')
        except Exception as e:
            flash(f"Erro ao gerar Registro Detalhado PDF: {str(e)}", "erro")
            return redirect(url_for('relatorio', mes=mes))

    return redirect(url_for('relatorio', mes=mes))

# ---------------------------------------------------------------------------
# Admin: gestão de usuários
# ---------------------------------------------------------------------------

@app.route('/admin/usuarios')
def admin_usuarios():
    if session.get('perfil') not in ('admin', 'coordenador'):
        return redirect(url_for('dashboard'))
    conn = get_db()
    usuarios = _fetchall(conn, "SELECT * FROM usuarios ORDER BY nome")
    conn.close()
    return render_template('admin_usuarios.html', usuarios=usuarios)


@app.route('/admin/usuarios/novo', methods=['GET', 'POST'])
def novo_usuario():
    if session.get('perfil') != 'admin':
        return redirect(url_for('dashboard'))
    erros = []
    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        login_ = request.form.get('login', '').strip()
        senha = request.form.get('senha', '').strip()
        perfil = request.form.get('perfil', 'entrevistador')
        unidade = request.form.get('unidade', 'Tomé-Açu (Sede)').strip()
        acesso_sibec = 1 if request.form.get('acesso_sibec') else 0
        email = request.form.get('email', '').strip() or None
        telefone = request.form.get('telefone', '').strip() or None
        if not nome:
            erros.append('Nome obrigatório.')
        if not login_:
            erros.append('Login obrigatório.')
        if not senha:
            erros.append('Senha obrigatória.')
        else:
            valida, msg_erro = _validar_senha_forte(senha)
            if not valida:
                erros.append(msg_erro)
        if not erros:
            try:
                conn = get_db()
                _exec(conn,
                    "INSERT INTO usuarios (nome,login,senha,perfil,acesso_sibec,trocar_senha,email,telefone,unidade) VALUES (?,?,?,?,?,?,?,?,?)",
                    (nome, login_, generate_password_hash(senha), perfil, acesso_sibec, 1, email, telefone, unidade)
                )
                conn.commit()
                conn.close()
                audit('CRIAR_USUARIO', f"login={login_} perfil={perfil}")
                flash(f'Usuário {nome} criado. O usuário deverá trocar a senha no primeiro acesso.', 'ok')
                return redirect(url_for('admin_usuarios'))
            except sqlite3.IntegrityError:
                erros.append('Login já existe.')
    return render_template('novo_usuario.html', erros=erros, form=request.form)


@app.route('/admin/usuarios/<int:uid>/editar', methods=['GET', 'POST'])
def editar_usuario(uid):
    if session.get('perfil') != 'admin':
        return redirect(url_for('dashboard'))
    conn = get_db()
    u = _fetchone(conn, "SELECT * FROM usuarios WHERE id=?", (uid,))
    erros = []
    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        login_ = request.form.get('login', '').strip()
        nova_senha = request.form.get('senha', '').strip()
        perfil = request.form.get('perfil', 'entrevistador')
        unidade = request.form.get('unidade', 'Tomé-Açu (Sede)').strip()
        acesso_sibec = 1 if request.form.get('acesso_sibec') else 0
        email = request.form.get('email', '').strip() or None
        telefone = request.form.get('telefone', '').strip() or None
        if not nome:
            erros.append('Nome obrigatório.')
        if nova_senha:
            valida, msg_erro = _validar_senha_forte(nova_senha)
            if not valida:
                erros.append(msg_erro)
        if not erros:
            if nova_senha:
                agora_iso = datetime.now(_TZ_BELEM).isoformat()
                _exec(conn,
                    "UPDATE usuarios SET nome=?,login=?,senha=?,perfil=?,acesso_sibec=?,trocar_senha=0,senha_alterada_em=?,email=?,telefone=?,unidade=? WHERE id=?",
                    (nome, login_, generate_password_hash(nova_senha), perfil, acesso_sibec, agora_iso, email, telefone, unidade, uid)
                )
            else:
                _exec(conn,
                    "UPDATE usuarios SET nome=?,login=?,perfil=?,acesso_sibec=?,email=?,telefone=?,unidade=? WHERE id=?",
                    (nome, login_, perfil, acesso_sibec, email, telefone, unidade, uid)
                )
            conn.commit()
            conn.close()
            audit('EDITAR_USUARIO', f"uid={uid} login={login_}")
            flash('Usuário atualizado com sucesso.', 'ok')
            return redirect(url_for('admin_usuarios'))
    conn.close()
    return render_template('editar_usuario.html', u=u, erros=erros)


@app.route('/admin/usuarios/<int:uid>/alternar-status', methods=['POST'])
def alternar_status_usuario(uid):
    """Suspende cautelarmente ou reativa o perfil de um operador (Informe nº 92 SAGICAD/MDS)."""
    if session.get('perfil') not in ('admin', 'coordenador'):
        return redirect(url_for('dashboard'))
    if uid == session.get('usuario_id'):
        flash('Você não pode suspender sua própria conta em uso.', 'aviso')
        return redirect(url_for('admin_usuarios'))
    conn = get_db()
    _assegurar_colunas_usuarios_conn(conn)
    u = _fetchone(conn, "SELECT * FROM usuarios WHERE id=?", (uid,))
    if u:
        u_dict = dict(u)
        atual = 1 if u_dict.get('ativo', 1) != 0 else 0
        novo_status = 0 if atual == 1 else 1
        _exec(conn, "UPDATE usuarios SET ativo=?, session_token=NULL WHERE id=?", (novo_status, uid))
        conn.commit()
        acao_txt = 'REATIVAR_OPERADOR' if novo_status == 1 else 'BLOQUEIO_CAUTELAR_OPERADOR'
        audit(acao_txt, f"uid={uid} login={u['login']} novo_status={'Ativo' if novo_status == 1 else 'Suspenso'}")
        if novo_status == 0:
            flash(f"🚫 Operador(a) {u['nome']} suspenso(a) cautelarmente (Informe nº 92 SAGICAD). Sua sessão ativa foi encerrada imediatamente.", 'aviso')
        else:
            flash(f"✅ Operador(a) {u['nome']} reativado(a) com sucesso.", 'ok')
    conn.close()
    return redirect(url_for('admin_usuarios'))


@app.route('/admin/usuarios/<int:uid>/excluir', methods=['POST'])
def excluir_usuario(uid):
    if session.get('perfil') != 'admin':
        return redirect(url_for('dashboard'))
    if uid != session['usuario_id']:
        conn = get_db()
        u = _fetchone(conn, "SELECT login FROM usuarios WHERE id=?", (uid,))
        _exec(conn, "DELETE FROM usuarios WHERE id=?", (uid,))
        conn.commit()
        conn.close()
        audit('EXCLUIR_USUARIO', f"uid={uid} login={u['login'] if u else '?'}")
        flash('Usuário excluído.', 'ok')
    return redirect(url_for('admin_usuarios'))


# ---------------------------------------------------------------------------
# Admin: log de auditoria e Painel de Integridade SAGICAD/MDS
# ---------------------------------------------------------------------------

@app.route('/admin/zerar-numeracao-vd', methods=['POST'])
def zerar_numeracao_vd():
    if session.get('perfil') != 'admin':
        return redirect(url_for('painel_visitas'))
    conn = get_db()
    _exec(conn, "DELETE FROM visita_contadores")
    _exec(conn, "UPDATE solicitacoes_visita SET numero_vd = NULL")
    conn.commit()
    conn.close()
    audit('NUMERACAO_VD_ZERADA', 'contador zerado pelo admin')
    flash('Numeração VD zerada. A próxima visita receberá VD-2026-000001.', 'ok')
    return redirect(url_for('painel_visitas'))


@app.route('/admin/auditoria')
def auditoria():
    if session.get('perfil') not in ('admin', 'coordenador'):
        return redirect(url_for('dashboard'))
    conn = get_db()
    _assegurar_colunas_usuarios_conn(conn)
    filtro = request.args.get('filtro', 'todos').strip()

    where_sql = ""
    if filtro == 'alertas':
        where_sql = "WHERE (acao LIKE 'ALERTA_%' OR acao LIKE '%BLOQUE%' OR acao LIKE 'SESSAO_ENCERRADA%' OR acao='LOGIN_FALHA')"
    elif filtro == 'fora_expediente':
        where_sql = "WHERE detalhe LIKE '%[FORA_EXPEDIENTE]%'"
    elif filtro == 'consultas':
        where_sql = "WHERE (acao LIKE 'CONSULTA_%' OR acao='BUSCA_DASHBOARD')"
    elif filtro == 'exportacoes':
        where_sql = "WHERE acao LIKE 'EXPORTAR_%'"

    registros = _fetchall(conn, f"SELECT * FROM audit_log {where_sql} ORDER BY criado_em DESC LIMIT 250")

    hoje_prefix = datetime.now(_TZ_BELEM).strftime('%Y-%m-%d') + '%'
    total_alertas = _fetchone(conn, "SELECT COUNT(*) as n FROM audit_log WHERE (acao LIKE 'ALERTA_%' OR acao LIKE '%BLOQUE%' OR acao LIKE 'SESSAO_ENCERRADA%')")['n']
    total_fora_exp = _fetchone(conn, "SELECT COUNT(*) as n FROM audit_log WHERE detalhe LIKE '%[FORA_EXPEDIENTE]%'")['n']

    ranking_hoje = _fetchall(conn,
        f"""SELECT usuario_nome, COUNT(*) as total_ops
            FROM audit_log
            WHERE criado_em LIKE {PH} AND usuario_nome IS NOT NULL AND usuario_nome != '?'
            GROUP BY usuario_nome
            ORDER BY total_ops DESC LIMIT 6""",
        (hoje_prefix,)
    )

    usuarios_all = _fetchall(conn, "SELECT id, nome, perfil, ativo, termo_aceito_em FROM usuarios")
    total_ativos = sum(1 for u in usuarios_all if dict(u).get('ativo', 1) != 0)
    total_termo_ok = sum(1 for u in usuarios_all if dict(u).get('ativo', 1) != 0 and dict(u).get('termo_aceito_em'))

    conn.close()
    return render_template(
        'auditoria.html',
        registros=registros,
        filtro=filtro,
        total_alertas=total_alertas,
        total_fora_exp=total_fora_exp,
        ranking_hoje=ranking_hoje,
        total_ativos=total_ativos,
        total_termo_ok=total_termo_ok,
    )


def _gerar_backup_zip_bytes():
    import zipfile
    import json

    buf = io.BytesIO()
    hoje_str = datetime.now(_TZ_BELEM).strftime('%Y-%m-%d_%H%M%S')
    zip_filename = f"Backup_CadUnico_COMPLETO_{hoje_str}.zip"

    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        conn = get_db()

        if not _is_pg():
            db_path = os.path.join(app.root_path, 'cadunico.db')
            if not os.path.exists(db_path):
                db_path = os.path.join(BASE_DIR, 'cadunico.db')
            if not os.path.exists(db_path):
                db_path = os.path.join(BASE_DIR, 'database.db')
            if os.path.exists(db_path):
                zf.write(db_path, arcname='banco_dados/cadunico.db')

        tabelas = [
            'usuarios', 'atendimentos', 'solicitacoes_visita',
            'config_relatorio', 'audit_log', 'visita_contadores', 'visita_fotos'
        ]
        manifest_counts = {}
        for tab in tabelas:
            try:
                rows = [dict(r) for r in _fetchall(conn, f"SELECT * FROM {tab}")]
                manifest_counts[tab] = len(rows)
                zf.writestr(f"tabelas_json/dados_{tab}.json", json.dumps(rows, indent=2, ensure_ascii=False))
            except Exception as e:
                manifest_counts[tab] = f"Erro: {str(e)}"
        conn.close()

        upload_dirs = [
            os.path.join(app.root_path, 'uploads'),
            os.path.join(BASE_DIR, 'uploads'),
            os.path.join(app.root_path, 'static', 'uploads'),
        ]
        for u_dir in upload_dirs:
            if os.path.exists(u_dir):
                for root, dirs, files in os.walk(u_dir):
                    for f in files:
                        full_p = os.path.join(root, f)
                        rel_p = os.path.relpath(full_p, u_dir)
                        zf.write(full_p, arcname=os.path.join('arquivos_anexos', rel_p))

        manifest = {
            'sistema': 'Sistema de Gestão do Cadastro Único e Programa Bolsa Família',
            'municipio': 'Tomé-Açu / PA',
            'versao_sistema': '2.5.0',
            'data_geracao': datetime.now(_TZ_BELEM).isoformat(),
            'fuso_horario': 'America/Belem (UTC-3)',
            'tabelas_backup': manifest_counts,
        }
        zf.writestr('manifesto_backup.json', json.dumps(manifest, indent=2, ensure_ascii=False))

    buf.seek(0)
    return buf, zip_filename


# ---------------------------------------------------------------------------
# Agendador de Backup Automático a cada 1 Hora (com Fechamento Diário às 14h)
# ---------------------------------------------------------------------------
import threading
import time

_BACKUP_HORARIO_RUNNING = False


def _executar_backup_local_automatico():
    """Gera o backup ZIP completo a cada 1 hora, salva localmente em backups_locais/ e envia ao Google Drive se configurado."""
    try:
        agora = datetime.now(_TZ_BELEM)
        buf, zip_filename = _gerar_backup_zip_bytes()
        zip_bytes = buf.getvalue()
        backup_dir = os.path.join(BASE_DIR, 'backups_locais')
        os.makedirs(backup_dir, exist_ok=True)

        hoje_str = agora.strftime('%Y-%m-%d_%H%M%S')
        is_fechamento_14h = (agora.hour == 14)

        if is_fechamento_14h:
            dest_filename = f"Backup_CadUnico_Diario_14H_{agora.strftime('%Y-%m-%d_%H%M%S')}.zip"
        else:
            dest_filename = f"Backup_CadUnico_1H_{hoje_str}.zip"

        dest_path = os.path.join(backup_dir, dest_filename)

        with open(dest_path, 'wb') as f:
            f.write(zip_bytes)

        # Rotaciona backups horários mantendo as ultimas 24 horas (preservando backups diarios de 14h)
        arquivos_horarios = sorted([
            os.path.join(backup_dir, fn) for fn in os.listdir(backup_dir)
            if (fn.startswith('Backup_CadUnico_1H_') or fn.startswith('Backup_CadUnico_12H_')) and fn.endswith('.zip')
        ], key=os.path.getmtime)

        while len(arquivos_horarios) > 24:
            rem = arquivos_horarios.pop(0)
            try:
                os.remove(rem)
            except Exception:
                pass

        # Se o Google Drive estiver configurado, envia a copia automatica de 1h tambem para a nuvem!
        gdrive_msg = ""
        try:
            cfg = get_config()
            gdrive_folder_id = cfg.get('gdrive_folder_id', '').strip() or os.environ.get('GDRIVE_FOLDER_ID', '').strip()
            creds_path = os.path.join(BASE_DIR, 'credentials.json')
            gdrive_configurado = bool(gdrive_folder_id) or os.path.exists(creds_path) or bool(os.environ.get('GOOGLE_CREDENTIALS_JSON')) or bool(cfg.get('gdrive_credentials_json', ''))
            
            if gdrive_configurado:
                ok_gd, res_gd = _enviar_para_google_drive(zip_bytes, dest_filename)
                if ok_gd:
                    gdrive_msg = " + Enviado ao Google Drive"
                else:
                    gdrive_msg = f" (Google Drive: {res_gd[:60]})"
        except Exception as ex_gd:
            app.logger.warning(f"Erro ao tentar enviar backup 1h para Google Drive: {ex_gd}")

        try:
            conn = get_db()
            acao_log = 'BACKUP_DIARIO_14H' if is_fechamento_14h else 'BACKUP_HORARIO_AUTOMATICO'
            _exec(conn,
                "INSERT INTO audit_log (usuario_id, usuario_nome, acao, detalhe, criado_em) VALUES (?,?,?,?,?)",
                (1, 'Sistema (Agendador 1h)', acao_log, f"arquivo={dest_filename}{gdrive_msg}", agora.isoformat())
            )
            conn.commit()
            conn.close()
        except Exception:
            pass

        app.logger.info(f"Backup automático gerado com sucesso: {dest_filename}{gdrive_msg}")
        return True, f"Backup gerado com sucesso: {dest_filename}{gdrive_msg}"
    except Exception as e:
        app.logger.error(f"Erro ao gerar backup automático de 1h: {e}")
        return False, str(e)


def _loop_backup_horario():
    """Loop contínuo em segundo plano que executa o backup local a cada 1 hora (3.600s)."""
    global _BACKUP_HORARIO_RUNNING
    _BACKUP_HORARIO_RUNNING = True
    INTERVALO_1H = 3600  # 1 hora (3.600 segundos)

    # Executa um backup inicial se ainda não houver nenhum na pasta
    try:
        backup_dir = os.path.join(BASE_DIR, 'backups_locais')
        os.makedirs(backup_dir, exist_ok=True)
        arquivos = [fn for fn in os.listdir(backup_dir) if fn.endswith('.zip')]
        if not arquivos:
            _executar_backup_local_automatico()
    except Exception:
        pass

    while True:
        time.sleep(INTERVALO_1H)
        try:
            _executar_backup_local_automatico()
        except Exception as e:
            app.logger.error(f"Erro no loop horário do backup local: {e}")


def _iniciar_scheduler_backup_12h():
    global _BACKUP_HORARIO_RUNNING
    if not _BACKUP_HORARIO_RUNNING:
        t = threading.Thread(target=_loop_backup_horario, daemon=True)
        t.start()


def _enviar_para_google_drive(zip_bytes, zip_filename):
    """Envia o backup em formato ZIP para a pasta configurada no Google Drive."""
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaIoBaseUpload

        SCOPES = ['https://www.googleapis.com/auth/drive.file', 'https://www.googleapis.com/auth/drive']
        
        cfg = get_config()
        creds_json = os.environ.get('GOOGLE_CREDENTIALS_JSON', '') or cfg.get('gdrive_credentials_json', '').strip()
        creds_path = os.path.join(BASE_DIR, 'credentials.json')

        if creds_json:
            import json
            info = json.loads(creds_json)
            creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        elif os.path.exists(creds_path):
            creds = service_account.Credentials.from_service_account_file(creds_path, scopes=SCOPES)
        else:
            return False, "Arquivo 'credentials.json' ou a variável 'GOOGLE_CREDENTIALS_JSON' não encontrada. Cadastre as credenciais no formulário abaixo."

        # Suporte a e-mail de delegação (Domain-Wide Delegation em Google Workspace)
        delegate_email = cfg.get('gdrive_delegate_email', '').strip() or os.environ.get('GDRIVE_DELEGATE_EMAIL', '').strip()
        if delegate_email and hasattr(creds, 'with_subject'):
            try:
                creds = creds.with_subject(delegate_email)
            except Exception as ex_del:
                app.logger.warning(f"Erro ao aplicar e-mail de delegação: {ex_del}")

        folder_id = cfg.get('gdrive_folder_id', '').strip() or os.environ.get('GDRIVE_FOLDER_ID', '').strip() or None
        
        if not folder_id:
            return False, (
                "O ID da pasta do Google Drive não foi configurado. Como Contas de Serviço (Service Account) não possuem "
                "espaço de armazenamento próprio, é obrigatório preencher o ID da pasta criada no seu Google Drive."
            )

        service = build('drive', 'v3', credentials=creds)

        file_metadata = {
            'name': zip_filename,
            'parents': [folder_id]
        }

        media = MediaIoBaseUpload(io.BytesIO(zip_bytes), mimetype='application/zip', resumable=True)

        file_obj = service.files().create(
            body=file_metadata,
            media_body=media,
            supportsAllDrives=True,
            supportsTeamDrives=True,
            fields='id, name, webViewLink'
        ).execute()
        
        link = file_obj.get('webViewLink', '')
        return True, f"Backup enviado com sucesso para o Google Drive! Arquivo: {zip_filename}"
    except Exception as e:
        err_msg = str(e)
        if "storageQuotaExceeded" in err_msg or "Service Accounts do not have storage quota" in err_msg:
            return False, (
                "⚠️ Erro de Cota do Google Drive (storageQuotaExceeded):\n\n"
                "As Contas de Serviço (Service Accounts) possuem cota 0 MB. Para que o Google receba o backup automaticamente, siga uma destas soluções simples:\n\n"
                "📌 SOLUÇÃO 1 (Recomendada - Drive Compartilhado):\n"
                "No seu Google Drive, vá em 'Drives compartilhados' ➔ 'Novo Drive Compartilhado' (ou crie a pasta dentro de um Drive de Equipe), adicione o e-mail da Conta de Serviço como membro/administrador e insira o ID da pasta abaixo.\n\n"
                "📌 SOLUÇÃO 2 (Delegação Google Workspace):\n"
                "Se a conta for Google Workspace da prefeitura, preencha o campo 'E-mail de Delegação' com seu e-mail institucional no formulário de configuração abaixo.\n\n"
                "📌 SOLUÇÃO 3 (Download Direto):\n"
                "Você pode usar a opção 'Baixar Backup Completo (.ZIP)' abaixo para baixar diretamente no computador."
            )
        return False, f"Erro ao enviar para o Google Drive: {err_msg}"


def _count_table(conn, table_name):
    try:
        r = _fetchone(conn, f"SELECT COUNT(*) as n FROM {table_name}")
        return r['n'] if r and r.get('n') is not None else 0
    except Exception:
        return 0


@app.route('/admin/central-backup')
def central_backup():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    try:
        conn = get_db()
        total_usuarios = _count_table(conn, "usuarios")
        total_atendimentos = _count_table(conn, "atendimentos")
        total_visitas = _count_table(conn, "solicitacoes_visita")
        total_audit = _count_table(conn, "audit_log")

        logs_raw = []
        try:
            logs_raw = _fetchall(conn,
                "SELECT * FROM audit_log WHERE acao LIKE 'BACKUP_%' OR acao='RESTAURAR_BACKUP' OR acao LIKE 'CONFIG_GOOGLE_%' ORDER BY id DESC LIMIT 15"
            )
        except Exception as ex_log:
            app.logger.warning(f"Erro ao buscar logs de auditoria de backup: {ex_log}")

        logs_historico = []
        for r in (logs_raw or []):
            try:
                r_dict = dict(r)
                r_dict['acao'] = str(r_dict.get('acao') or '')
                r_dict['usuario_nome'] = str(r_dict.get('usuario_nome') or 'Sistema')
                r_dict['detalhe'] = str(r_dict.get('detalhe') or '—')
                c_val = r_dict.get('criado_em')
                if c_val:
                    if hasattr(c_val, 'strftime'):
                        r_dict['criado_em'] = c_val.strftime('%d/%m/%Y às %H:%M:%S')
                    else:
                        s_val = str(c_val)
                        r_dict['criado_em'] = s_val[:19].replace('T', ' ')
                else:
                    r_dict['criado_em'] = '—'
                logs_historico.append(r_dict)
            except Exception:
                pass

        tamanho_db_kb = 0
        if _is_pg():
            try:
                row_sz = _fetchone(conn, "SELECT pg_database_size(current_database()) as size_bytes")
                if row_sz and row_sz.get('size_bytes') is not None:
                    tamanho_db_kb = round(row_sz['size_bytes'] / 1024, 1)
            except Exception:
                pass
        else:
            try:
                db_path = os.path.join(app.root_path, 'cadunico.db')
                if not os.path.exists(db_path):
                    db_path = os.path.join(BASE_DIR, 'cadunico.db')
                if not os.path.exists(db_path):
                    db_path = os.path.join(BASE_DIR, 'database.db')
                if os.path.exists(db_path):
                    tamanho_db_kb = round(os.path.getsize(db_path) / 1024, 1)
            except Exception:
                pass

        try:
            conn.close()
        except Exception:
            pass

        agora_str = datetime.now(_TZ_BELEM).strftime('%d/%m/%Y às %H:%M:%S')

        cfg = get_config()
        gdrive_folder_id = cfg.get('gdrive_folder_id', '').strip() or os.environ.get('GDRIVE_FOLDER_ID', '').strip()
        creds_path = os.path.join(BASE_DIR, 'credentials.json')
        gdrive_configurado = bool(gdrive_folder_id) or os.path.exists(creds_path) or bool(os.environ.get('GOOGLE_CREDENTIALS_JSON')) or bool(cfg.get('gdrive_credentials_json', ''))

        # Lista backups locais salvos em backups_locais/
        backups_locais_lista = []
        backup_dir = os.path.join(BASE_DIR, 'backups_locais')
        if os.path.exists(backup_dir):
            for fn in sorted(os.listdir(backup_dir), reverse=True):
                if fn.endswith('.zip'):
                    fp = os.path.join(backup_dir, fn)
                    try:
                        sz_mb = round(os.path.getsize(fp) / (1024 * 1024), 2)
                        dt_mod = datetime.fromtimestamp(os.path.getmtime(fp), _TZ_BELEM).strftime('%d/%m/%Y às %H:%M:%S')
                        backups_locais_lista.append({
                            'filename': fn,
                            'tamanho_mb': sz_mb,
                            'criado_em': dt_mod,
                        })
                    except Exception:
                        pass

        stats = {
            'total_usuarios': total_usuarios,
            'total_atendimentos': total_atendimentos,
            'total_visitas': total_visitas,
            'total_audit': total_audit,
            'tamanho_db_kb': tamanho_db_kb,
            'tamanho_db_mb': round(tamanho_db_kb / 1024, 2),
            'agora_str': agora_str,
            'gdrive_folder_id': gdrive_folder_id,
            'gdrive_delegate_email': cfg.get('gdrive_delegate_email', '').strip() or os.environ.get('GDRIVE_DELEGATE_EMAIL', '').strip(),
            'gdrive_configurado': gdrive_configurado,
            'has_credentials_file': os.path.exists(creds_path),
            'backups_locais_lista': backups_locais_lista,
            'total_backups_locais': len(backups_locais_lista)
        }

        return render_template('central_backup.html', stats=stats, logs_historico=logs_historico, cfg=cfg)
    except Exception as e:
        app.logger.error(f"Erro ao carregar central_backup: {e}", exc_info=True)
        flash(f"Atenção ao abrir Central de Backup: {str(e)}", "erro")
        return redirect(url_for('dashboard'))


@app.route('/admin/backup/local-agora', methods=['POST'])
def backup_local_agora():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    sucesso, msg = _executar_backup_local_automatico()
    if sucesso:
        flash(f'✓ {msg}', 'ok')
    else:
        flash(f'Erro ao executar backup local: {msg}', 'erro')
    return redirect(url_for('central_backup'))


@app.route('/admin/backup/local/download/<path:filename>', methods=['GET'])
def download_backup_local(filename):
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    filename = os.path.basename(filename)
    backup_dir = os.path.join(BASE_DIR, 'backups_locais')
    fp = os.path.join(backup_dir, filename)

    if not os.path.exists(fp):
        flash('Arquivo de backup local não encontrado.', 'erro')
        return redirect(url_for('central_backup'))

    return send_file(fp, mimetype='application/zip', as_attachment=True, download_name=filename)


@app.route('/admin/backup/local/excluir/<path:filename>', methods=['POST'])
def excluir_backup_local(filename):
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    filename = os.path.basename(filename)
    backup_dir = os.path.join(BASE_DIR, 'backups_locais')
    fp = os.path.join(backup_dir, filename)

    if os.path.exists(fp):
        try:
            os.remove(fp)
            audit('BACKUP_LOCAL_EXCLUIDO', f"arquivo={filename}")
            flash('Backup local excluído com sucesso.', 'ok')
        except Exception as e:
            flash(f'Erro ao excluir arquivo: {e}', 'erro')
    else:
        flash('Arquivo não encontrado.', 'erro')

    return redirect(url_for('central_backup'))


@app.route('/admin/config-gdrive', methods=['POST'])
def config_gdrive():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    folder_id = request.form.get('gdrive_folder_id', '').strip()
    if folder_id:
        set_config('gdrive_folder_id', folder_id)

    delegate_email = request.form.get('gdrive_delegate_email', '').strip()
    if delegate_email:
        set_config('gdrive_delegate_email', delegate_email)

    file_creds = request.files.get('credentials_file')
    if file_creds and file_creds.filename:
        dest_p = os.path.join(BASE_DIR, 'credentials.json')
        file_creds.save(dest_p)
        flash('Arquivo de credenciais credentials.json salvo com sucesso!', 'ok')

    json_txt = request.form.get('gdrive_json_txt', '').strip()
    if json_txt:
        set_config('gdrive_credentials_json', json_txt)
        dest_p = os.path.join(BASE_DIR, 'credentials.json')
        try:
            with open(dest_p, 'w', encoding='utf-8') as f:
                f.write(json_txt)
        except Exception:
            pass
        flash('Credenciais JSON salvas no sistema com sucesso!', 'ok')

    audit('CONFIG_GOOGLE_DRIVE', f"folder_id={folder_id} delegate={delegate_email}")
    flash('Configurações do Google Drive atualizadas com sucesso!', 'ok')
    return redirect(url_for('central_backup'))


@app.route('/admin/backup/drive', methods=['POST'])
def backup_drive():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    buf, zip_filename = _gerar_backup_zip_bytes()
    sucesso, msg = _enviar_para_google_drive(buf.getvalue(), zip_filename)

    if sucesso:
        audit('BACKUP_GOOGLE_DRIVE_SUCESSO', f"arquivo={zip_filename}")
        flash(msg, 'ok')
    else:
        audit('BACKUP_GOOGLE_DRIVE_ERRO', f"erro={msg}")
        flash(msg, 'erro')

    return redirect(url_for('central_backup'))


@app.route('/admin/backup')
def admin_backup():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    buf, zip_filename = _gerar_backup_zip_bytes()
    audit('BACKUP_SISTEMA_ZIP', f"arquivo={zip_filename}")
    return send_file(
        buf,
        as_attachment=True,
        download_name=zip_filename,
        mimetype='application/zip'
    )


def _gerar_backup_excel_bytes():
    """Gera o arquivo .xlsx completo de backup dos dados do banco e retorna (buf_bytes, filename)."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    conn = get_db()

    ws_at = wb.active
    ws_at.title = "Atendimentos"
    ats = [dict(r) for r in _fetchall(conn, "SELECT a.id AS id, a.data, a.cpf, a.nome_rf, a.bairro, a.codigo_familiar, a.qtd_membros, a.renda_per_capita, a.origem, a.tipos, a.usuario_id, a.criado_em, a.orgao_encaminhador, a.orgao_outro, a.numero_oficio, a.data_encaminhamento, a.servidor_encaminhador, a.motivo_encaminhamento, a.obs_encaminhamento, a.situacao_encaminhamento, u.nome AS entrevistador FROM atendimentos a JOIN usuarios u ON a.usuario_id=u.id ORDER BY a.id DESC")]
    headers_at = ['ID', 'Data', 'CPF', 'Nome do RF', 'Origem', 'Tipos', 'Entrevistador', 'Criado em', 'Órgão Encaminhador', 'Situação']
    ws_at.append(headers_at)
    for at in ats:
        ws_at.append([
            at.get('id'), at.get('data'), at.get('cpf'), at.get('nome_rf'),
            at.get('origem'), at.get('tipos'), at.get('entrevistador'),
            at.get('criado_em'), at.get('orgao_encaminhador') or '—', at.get('situacao_encaminhamento') or 'Atendido'
        ])

    ws_v = wb.create_sheet("Visitas Domiciliares")
    visitas = [dict(r) for r in _fetchall(conn, "SELECT sv.id AS id, sv.cpf_rf, sv.nome_rf, sv.logradouro, sv.numero, sv.complemento, sv.bairro, sv.referencia, sv.zona, sv.motivo, sv.data_realizada, sv.status, sv.solicitante_id, sv.responsavel_id, sv.observacoes, sv.motivo_cancelamento, sv.anexo_url, sv.anexo_nome, sv.atendimento_id, sv.criado_em, sv.atualizado_em, sv.parecer_tecnico_txt, sv.numero_vd, sv.parecer_as_url, sv.parecer_as_nome, sv.telefone1, sv.telefone2, sol.nome AS solicitante_nome, res.nome AS responsavel_nome FROM solicitacoes_visita sv LEFT JOIN usuarios sol ON sol.id=sv.solicitante_id LEFT JOIN usuarios res ON res.id=sv.responsavel_id ORDER BY sv.id DESC")]
    headers_v = ['ID', 'Nº VD', 'CPF RF', 'Nome RF', 'Logradouro', 'Número', 'Bairro', 'Motivo', 'Status', 'Data Realizada', 'Solicitante', 'Responsável', 'Parecer Técnico']
    ws_v.append(headers_v)
    for v in visitas:
        ws_v.append([
            v.get('id'), v.get('numero_vd') or f"#{v.get('id')}", v.get('cpf_rf'), v.get('nome_rf'),
            v.get('logradouro'), v.get('numero'), v.get('bairro'), v.get('motivo'),
            v.get('status'), v.get('data_realizada') or '—', v.get('solicitante_nome') or '—',
            v.get('responsavel_nome') or '—', v.get('parecer_tecnico_txt') or '—'
        ])

    ws_u = wb.create_sheet("Usuários")
    users = [dict(r) for r in _fetchall(conn, "SELECT id, nome, login, perfil, unidade, email, telefone, acesso_sibec, tentativas_login FROM usuarios ORDER BY id")]
    headers_u = ['ID', 'Nome', 'Login', 'Perfil', 'Unidade', 'E-mail', 'Telefone', 'Acesso SIBEC', 'Falhas Login']
    ws_u.append(headers_u)
    for u in users:
        ws_u.append([
            u.get('id'), u.get('nome'), u.get('login'), u.get('perfil'),
            u.get('unidade'), u.get('email') or '—', u.get('telefone') or '—',
            'Sim' if u.get('acesso_sibec') else 'Não', u.get('tentativas_login', 0)
        ])

    ws_aud = wb.create_sheet("Histórico Auditoria")
    audits = [dict(r) for r in _fetchall(conn, "SELECT id, usuario_nome, acao, detalhe, ip, criado_em FROM audit_log ORDER BY id DESC LIMIT 1000")]
    headers_aud = ['ID', 'Usuário', 'Ação', 'Detalhes', 'IP', 'Data/Hora']
    ws_aud.append(headers_aud)
    for a in audits:
        ws_aud.append([
            a.get('id'), a.get('usuario_nome') or '—', a.get('acao'),
            a.get('detalhe') or '—', a.get('ip') or '—', a.get('criado_em')
        ])

    conn.close()

    fill_hdr = PatternFill("solid", fgColor="00542A")
    font_hdr = Font(bold=True, color="FFFFFF")
    for ws in [ws_at, ws_v, ws_u, ws_aud]:
        for cell in ws[1]:
            cell.fill = fill_hdr
            cell.font = font_hdr
            cell.alignment = Alignment(horizontal='center', vertical='center')
        for col in ws.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            col_letter = get_column_letter(col[0].column)
            ws.column_dimensions[col_letter].width = max(max_len + 4, 12)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    hoje_str = datetime.now(_TZ_BELEM).strftime('%Y-%m-%d_%Hh%M')
    xlsx_filename = f"Backup_CadUnico_SETAS_{hoje_str}.xlsx"
    return buf, xlsx_filename


def _enviar_backup_telegram(bot_token=None, chat_id=None):
    """Envia o arquivo de backup completo do sistema em formato ZIP (.zip) para o grupo/chat do Telegram."""
    cfg = get_config()
    bot_token = (bot_token or cfg.get('telegram_bot_token', '')).strip()
    chat_id = (chat_id or cfg.get('telegram_chat_id', '')).strip()

    if not bot_token or not chat_id:
        return False, "Token do Bot do Telegram e Chat ID são obrigatórios."

    try:
        buf, filename = _gerar_backup_zip_bytes()
        url = f"https://api.telegram.org/bot{bot_token}/sendDocument"

        agora_str = datetime.now(_TZ_BELEM).strftime('%d/%m/%Y às %H:%M')
        caption = (
            f"📦 *BACKUP COMPLETO DO SISTEMA (.ZIP) — SETAS*\n"
            f"🏛️ *Sistema:* Cadastro Único & PBF Tomé-Açu\n"
            f"🗓️ *Data/Hora:* {agora_str}\n"
            f"📄 *Arquivo:* `{filename}`\n"
            f"📁 *Conteúdo:* Banco de Dados + Anexos + Tabelas JSON + Manifesto\n"
            f"✅ Backup de segurança completo enviado com sucesso!"
        )

        import urllib.request
        import json

        boundary = '----WebKitFormBoundary' + datetime.now().strftime('%Y%m%d%H%M%S')
        body = bytearray()

        body.extend(f'--{boundary}\r\n'.encode('utf-8'))
        body.extend(f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode('utf-8'))

        body.extend(f'--{boundary}\r\n'.encode('utf-8'))
        body.extend(f'Content-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'.encode('utf-8'))

        body.extend(f'--{boundary}\r\n'.encode('utf-8'))
        body.extend(f'Content-Disposition: form-data; name="parse_mode"\r\n\r\nMarkdown\r\n'.encode('utf-8'))

        body.extend(f'--{boundary}\r\n'.encode('utf-8'))
        body.extend(f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode('utf-8'))
        body.extend(f'Content-Type: application/zip\r\n\r\n'.encode('utf-8'))
        body.extend(buf.getvalue())
        body.extend(f'\r\n--{boundary}--\r\n'.encode('utf-8'))

        req = urllib.request.Request(url, data=bytes(body), headers={
            'Content-Type': f'multipart/form-data; boundary={boundary}'
        })

        with urllib.request.urlopen(req, timeout=30) as resp:
            res_data = json.loads(resp.read().decode('utf-8'))
            if res_data.get('ok'):
                iso_agora = datetime.now(_TZ_BELEM).strftime('%d/%m/%Y %H:%M:%S')
                set_config('telegram_ultimo_backup', iso_agora)
                audit('BACKUP_TELEGRAM_BOT', f"chat_id={chat_id} arquivo={filename}")
                return True, "Backup enviado para o Telegram com sucesso!"
            else:
                err_desc = res_data.get('description', 'Erro desconhecido na API do Telegram')
                return False, f"Telegram API erro: {err_desc}"
    except Exception as e:
        return False, f"Falha no envio do backup para o Telegram: {str(e)}"


@app.route('/health')
def health():
    """Endpoint leve de verificação de saúde (Health Check) para o Render."""
    return jsonify({
        'status': 'ok',
        'horario': datetime.now(_TZ_BELEM).isoformat()
    }), 200


@app.route('/api/v1/cron/backup-telegram', methods=['GET', 'POST'])
def api_cron_backup_telegram():
    """Endpoint para ser invocado via Cron Job do Render (ou serviço externo de agendamento)."""
    cfg = get_config()
    ativo = cfg.get('telegram_backup_ativo', '0') == '1'
    bot_token = cfg.get('telegram_bot_token', '').strip()
    chat_id = cfg.get('telegram_chat_id', '').strip()

    secret_param = request.args.get('secret') or request.headers.get('X-CRON-SECRET')
    cron_secret = cfg.get('token_integracao_beneficios', 'setas-beneficios-token-2026')
    if secret_param and secret_param != cron_secret:
        return jsonify({'sucesso': False, 'mensagem': 'Segredo do Cron inválido.'}), 401

    if not ativo or not bot_token or not chat_id:
        return jsonify({'sucesso': False, 'mensagem': 'Backup do Telegram desativado ou incompleto nas configurações.'}), 200

    sucesso, msg = _enviar_backup_telegram(bot_token, chat_id)
    return jsonify({'sucesso': sucesso, 'mensagem': msg}), 200


def _validar_token_api_setas():
    """Valida token recebido via Header ou Query Param contra o configurado no sistema."""
    cfg = get_config()
    token_esperado = (cfg.get('token_integracao_beneficios') or os.environ.get('SETAS_API_TOKEN', 'setas-beneficios-token-2026')).strip()
    token_recebido = (
        request.headers.get('X-SETAS-API-TOKEN') or
        request.headers.get('X-CRON-SECRET') or
        request.args.get('token') or
        request.args.get('secret')
    )
    if not token_recebido:
        auth_hdr = request.headers.get('Authorization', '')
        if auth_hdr.startswith('Bearer '):
            token_recebido = auth_hdr.split(' ', 1)[1].strip()

    if not token_recebido or not token_esperado:
        return False
    return hmac.compare_digest(str(token_recebido), str(token_esperado))


def _mascarar_nome_lgpd(nome):
    if not nome:
        return ""
    partes = nome.strip().split()
    mascarado = []
    for p in partes:
        if len(p) <= 2:
            mascarado.append(p)
        else:
            mascarado.append(p[0] + '*' * (len(p) - 1))
    return ' '.join(mascarado)


def _mascarar_cpf_lgpd(cpf):
    nums = ''.join(c for c in (cpf or '') if c.isdigit())
    if len(nums) == 11:
        return f"{nums[:3]}.***.***-{nums[-2:]}"
    return "***.***.***-**"


@app.route('/api/v1/public/consultar/<cpf>', methods=['GET'])
def api_public_consultar_cpf(cpf):
    """Verifica a existência do cidadão no banco de dados do Cadastro Único com máscara LGPD no nome."""
    # 1. Rate limiting: máx 10 consultas por minuto por IP
    if not _check_rate_limit(f"pub_cpf_{request.remote_addr}", max_requests=10, window_seconds=60):
        audit('RATE_LIMIT_EXCEDIDO', f"rota=/api/v1/public/consultar ip={request.remote_addr}")
        return jsonify({
            'encontrado': False,
            'mensagem': 'Limite de requisições excedido. Aguarde 1 minuto para novas consultas.'
        }), 429

    cpf_limpo = ''.join(c for c in cpf if c.isdigit())
    if not cpf_limpo or not validar_cpf(cpf_limpo):
        return jsonify({'encontrado': False, 'mensagem': 'CPF inválido.'}), 400

    conn = get_db()
    at = _fetchone(conn, """
        SELECT a.id, a.data, a.cpf, a.nome_rf, a.bairro, a.codigo_familiar, u.unidade
        FROM atendimentos a
        LEFT JOIN usuarios u ON a.usuario_id = u.id
        WHERE REPLACE(REPLACE(REPLACE(a.cpf, '.', ''), '-', ''), ' ', '') = ?
        ORDER BY a.id DESC LIMIT 1
    """, (cpf_limpo,))
    conn.close()

    audit('CONSULTA_PUBLICA_CPF', f"cpf_mascarado={_mascarar_cpf_lgpd(cpf_limpo)} encontrado={bool(at)}")

    if not at:
        return jsonify({
            'encontrado': False,
            'mensagem': 'Cidadão não localizado na base municipal do Cadastro Único.'
        }), 404

    return jsonify({
        'encontrado': True,
        'cpf_mascarado': _mascarar_cpf_lgpd(at['cpf']),
        'nome_mascarado': _mascarar_nome_lgpd(at['nome_rf']),
        'status_cadastro': 'Cadastrado no Município de Tomé-Açu',
        'bairro_ou_comunidade': at['bairro'] or 'Não informado',
        'polo_referencia': at['unidade'] or 'Tomé-Açu (Sede)',
        'ultimo_atendimento': at['data']
    }), 200


@app.route('/api/v1/integracao/beneficios/consultar/<cpf_ou_codfam>', methods=['GET'])
def api_integracao_consultar_familia(cpf_ou_codfam):
    """Retorna a ficha familiar completa (Nome, CPF, Bairro, Código Familiar, Qtd. Membros, Renda Per Capita e Histórico)."""
    if not _validar_token_api_setas():
        return jsonify({'sucesso': False, 'mensagem': 'Acesso não autorizado. Token da API inválido ou ausente.'}), 401

    termo = cpf_ou_codfam.strip()
    termo_limpo = ''.join(c for c in termo if c.isdigit())
    if not termo_limpo:
        return jsonify({'sucesso': False, 'mensagem': 'Parâmetro de busca inválido.'}), 400

    conn = get_db()
    at = _fetchone(conn, """
        SELECT a.id, a.data, a.cpf, a.nome_rf, a.bairro, a.codigo_familiar, 
               a.qtd_membros, a.renda_per_capita, a.origem, u.nome as entrevistador_nome, u.unidade
        FROM atendimentos a
        LEFT JOIN usuarios u ON a.usuario_id = u.id
        WHERE REPLACE(REPLACE(REPLACE(a.cpf, '.', ''), '-', ''), ' ', '') = ?
           OR a.codigo_familiar = ?
        ORDER BY a.id DESC LIMIT 1
    """, (termo_limpo, termo))

    if not at:
        conn.close()
        return jsonify({
            'sucesso': False,
            'mensagem': 'Família não localizada no banco do Cadastro Único.'
        }), 404

    cpf_ref = at['cpf']
    historico = _fetchall(conn, """
        SELECT a.id, a.data, a.tipos, a.origem, u.nome as entrevistador
        FROM atendimentos a
        LEFT JOIN usuarios u ON a.usuario_id = u.id
        WHERE a.cpf = ?
        ORDER BY a.id DESC LIMIT 20
    """, (cpf_ref,))

    visitas = _fetchall(conn, """
        SELECT sv.id, sv.numero_vd, sv.status, sv.motivo, sv.zona, sv.bairro, sv.criado_em, sv.data_realizada
        FROM solicitacoes_visita sv
        WHERE sv.cpf_rf = ?
        ORDER BY sv.id DESC LIMIT 10
    """, (cpf_ref,))
    conn.close()

    return jsonify({
        'sucesso': True,
        'dados_familia': {
            'nome_rf': at['nome_rf'],
            'cpf': at['cpf'],
            'codigo_familiar': at['codigo_familiar'],
            'bairro': at['bairro'],
            'qtd_membros': at['qtd_membros'],
            'renda_per_capita': at['renda_per_capita'],
            'polo_atendimento': at['unidade'] or 'Tomé-Açu (Sede)',
            'ultimo_atendimento_data': at['data'],
            'ultimo_entrevistador': at['entrevistador_nome']
        },
        'historico_atendimentos': [dict(h) for h in historico],
        'solicitacoes_visita': [dict(v) for v in visitas]
    }), 200


@app.route('/api/v1/integracao/beneficios/conceder', methods=['POST'])
def api_integracao_conceder_beneficio():
    """Registra a concessão de um benefício eventual diretamente na ficha da família no CadÚnico."""
    if not _validar_token_api_setas():
        return jsonify({'sucesso': False, 'mensagem': 'Acesso não autorizado. Token da API inválido ou ausente.'}), 401

    dados = request.get_json(silent=True) or request.form or {}
    cpf = dados.get('cpf', '').strip()
    tipo_beneficio = dados.get('tipo_beneficio', 'Benefício Eventual').strip()
    observacao = dados.get('observacao', '').strip()
    orgao_concessor = dados.get('orgao_concessor', 'SETAS / Benefícios Eventuais').strip()

    cpf_limpo = ''.join(c for c in cpf if c.isdigit())
    if not cpf_limpo:
        return jsonify({'sucesso': False, 'mensagem': 'CPF é obrigatório.'}), 400

    conn = get_db()
    at_existente = _fetchone(conn, """
        SELECT a.cpf, a.nome_rf, a.bairro, a.codigo_familiar, a.qtd_membros, a.renda_per_capita, a.usuario_id
        FROM atendimentos a
        WHERE REPLACE(REPLACE(REPLACE(a.cpf, '.', ''), '-', ''), ' ', '') = ?
        ORDER BY a.id DESC LIMIT 1
    """, (cpf_limpo,))

    agora = datetime.now(_TZ_BELEM)
    data_hoje = agora.strftime('%d/%m/%Y')

    nome_rf = at_existente['nome_rf'] if at_existente else dados.get('nome_rf', 'Cidadão Beneficiário')
    bairro = at_existente['bairro'] if at_existente else (dados.get('bairro') or 'Centro (Sede)')
    cod_fam = at_existente['codigo_familiar'] if at_existente else (dados.get('codigo_familiar') or '00000000000')
    qtd_m = at_existente['qtd_membros'] if at_existente else (dados.get('qtd_membros') or 1)
    renda = at_existente['renda_per_capita'] if at_existente else (dados.get('renda_per_capita') or 'R$ 0,00')
    uid = at_existente['usuario_id'] if at_existente else 1

    tipo_txt = f"Concessão de Benefício: {tipo_beneficio}"
    protocolo = f"BENEF-{agora.strftime('%Y%m%d%H%M%S')}"
    obs_final = f"Protocolo: {protocolo} | Órgão: {orgao_concessor} | Obs: {observacao}"

    erros = _salvar_atendimento(
        conn, data_hoje, cpf, nome_rf, 'Encaminhado', [tipo_txt], uid,
        bairro=bairro, codigo_familiar=cod_fam, qtd_membros=qtd_m, renda_per_capita=renda,
        orgao_encaminhador=orgao_concessor, numero_oficio=protocolo,
        motivo_encaminhamento=tipo_beneficio, obs_encaminhamento=obs_final,
        situacao_encaminhamento='Atendido'
    )
    conn.commit()
    conn.close()

    if erros:
        return jsonify({'sucesso': False, 'erros': erros}), 400

    audit('API_CONCESSAO_BENEFICIO', f"cpf={cpf} beneficio={tipo_beneficio} protocolo={protocolo}")
    return jsonify({
        'sucesso': True,
        'mensagem': 'Benefício eventual registrado com sucesso no histórico da família!',
        'protocolo': protocolo,
        'cpf': cpf,
        'nome_rf': nome_rf,
        'tipo_beneficio': tipo_beneficio,
        'data_registro': agora.strftime('%d/%m/%Y %H:%M:%S')
    }), 201


@app.route('/api/v1/openapi.json', methods=['GET'])
def api_openapi_json():
    """Especificação OpenAPI 3.0 dos serviços REST da SETAS."""
    spec = {
        "openapi": "3.0.3",
        "info": {
            "title": "API de Integração Cadastro Único & Benefícios Eventuais SETAS",
            "version": "1.0.0",
            "description": "API REST oficial para integração da base municipal do Cadastro Único com a rede socioassistencial (CRAS, CREAS, Benefícios Eventuais e Órgãos de Controle) de Tomé-Açu/PA."
        },
        "servers": [
            {"url": request.host_url.rstrip('/'), "description": "Servidor Atual"}
        ],
        "paths": {
            "/api/v1/public/consultar/{cpf}": {
                "get": {
                    "summary": "Consulta Pública com Máscara LGPD",
                    "description": "Verifica se o CPF informado possui registro ativo no município, retornando nome e CPF mascarados.",
                    "parameters": [
                        {"name": "cpf", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {"description": "Cidadão localizado"},
                        "404": {"description": "Não encontrado"}
                    }
                }
            },
            "/api/v1/integracao/beneficios/consultar/{cpf_ou_codfam}": {
                "get": {
                    "summary": "Consulta Completa de Família",
                    "description": "Retorna todos os dados da composição familiar e histórico de atendimentos/visitas. Requer token.",
                    "security": [{"ApiKeyAuth": []}],
                    "parameters": [
                        {"name": "cpf_ou_codfam", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {"description": "Ficha familiar completa"},
                        "401": {"description": "Token inválido ou não informado"}
                    }
                }
            },
            "/api/v1/integracao/beneficios/conceder": {
                "post": {
                    "summary": "Registrar Concessão de Benefício Eventual",
                    "description": "Lança o registro de concessão de benefício na ficha do cidadão.",
                    "security": [{"ApiKeyAuth": []}],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "cpf": {"type": "string"},
                                        "tipo_beneficio": {"type": "string"},
                                        "observacao": {"type": "string"},
                                        "orgao_concessor": {"type": "string"}
                                    },
                                    "required": ["cpf", "tipo_beneficio"]
                                }
                            }
                        }
                    },
                    "responses": {
                        "201": {"description": "Benefício registrado com sucesso"},
                        "401": {"description": "Não autorizado"}
                    }
                }
            }
        },
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-SETAS-API-TOKEN"
                }
            }
        }
    }
    return jsonify(spec), 200


@app.route('/portal-api', methods=['GET'])
@app.route('/api/v1/portal', methods=['GET'])
@app.route('/api/docs', methods=['GET'])
@app.route('/desenvolvedores', methods=['GET'])
def portal_api():
    """Página interativa com o Portal da API e documentação OpenAPI."""
    cfg = get_config()
    token_api = cfg.get('token_integracao_beneficios', 'setas-beneficios-token-2026')
    return render_template('portal_api.html', token_api=token_api, api_token=token_api)


@app.route('/admin/backup/excel')
def backup_excel():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    buf, xlsx_filename = _gerar_backup_excel_bytes()
    audit('BACKUP_SISTEMA_EXCEL', f"arquivo={xlsx_filename}")
    return send_file(
        buf,
        as_attachment=True,
        download_name=xlsx_filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/admin/config-telegram-backup', methods=['POST'])
def config_telegram_backup():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    bot_token = request.form.get('telegram_bot_token', '').strip()
    chat_id = request.form.get('telegram_chat_id', '').strip()
    frequencia = request.form.get('telegram_backup_frequencia', '1h').strip()
    ativo = '1' if request.form.get('telegram_backup_ativo') == '1' else '0'

    set_config('telegram_bot_token', bot_token)
    set_config('telegram_chat_id', chat_id)
    set_config('telegram_backup_frequencia', frequencia)
    set_config('telegram_backup_ativo', ativo)

    audit('CONFIG_TELEGRAM_BACKUP', f"ativo={ativo} freq={frequencia} chat_id={chat_id}")
    flash('Configurações do Backup do Telegram salvas com sucesso!', 'ok')
    return redirect(url_for('central_backup'))


@app.route('/admin/testar-backup-telegram', methods=['POST'])
def testar_backup_telegram():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    sucesso, msg = _enviar_backup_telegram()
    if sucesso:
        flash(f"✅ {msg}", 'ok')
    else:
        flash(f"❌ {msg}", 'erro')
    return redirect(url_for('central_backup'))


@app.route('/admin/restaurar-backup', methods=['POST'])
def restaurar_backup():
    if _requer_login() or session.get('perfil') != 'admin':
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    import zipfile
    import json

    arquivo = request.files.get('arquivo_backup')
    if not arquivo or not arquivo.filename:
        flash('Por favor, selecione um arquivo de backup (.zip ou .db).', 'erro')
        return redirect(url_for('central_backup'))

    filename = arquivo.filename.lower()
    conn = get_db()
    total_restaurados = 0
    tabelas_afetadas = set()

    def _get_target_cols(t_name):
        try:
            if _is_pg():
                rows_c = _fetchall(conn, f"SELECT column_name FROM information_schema.columns WHERE table_name='{t_name}'")
                return set(r['column_name'] for r in rows_c)
            else:
                rows_c = conn.execute(f"PRAGMA table_info({t_name})").fetchall()
                return set(r[1] for r in rows_c)
        except Exception:
            return set()

    def _bulk_insert_table(t_name, rows_list):
        if not rows_list:
            return 0
        from collections import defaultdict
        t_cols = _get_target_cols(t_name)
        batches = defaultdict(list)
        for r in rows_list:
            row_filt = {k: v for k, v in r.items() if not t_cols or k in t_cols}
            if not row_filt:
                continue
            cols_tuple = tuple(sorted(row_filt.keys()))
            vals = [row_filt[k] for k in cols_tuple]
            batches[cols_tuple].append(vals)

        count_added = 0
        cur = conn.cursor()
        for cols_tuple, val_matrix in batches.items():
            if not val_matrix:
                continue
            cols_str = ', '.join(cols_tuple)
            placeholders = ', '.join([str(PH)] * len(cols_tuple))
            if _is_pg():
                sql = f"INSERT INTO {t_name} ({cols_str}) VALUES ({placeholders}) ON CONFLICT DO NOTHING"
                try:
                    import psycopg2.extras
                    psycopg2.extras.execute_batch(cur, _adapt_sql(sql), val_matrix, page_size=200)
                except Exception:
                    for v in val_matrix:
                        try:
                            cur.execute(_adapt_sql(sql), v)
                        except Exception:
                            pass
            else:
                sql = f"INSERT OR IGNORE INTO {t_name} ({cols_str}) VALUES ({placeholders})"
                cur.executemany(_adapt_sql(sql), val_matrix)
            count_added += len(val_matrix)
        return count_added

    try:
        if filename.endswith('.zip'):
            zip_buf = io.BytesIO(arquivo.read())
            with zipfile.ZipFile(zip_buf, 'r') as zf:
                for name in zf.namelist():
                    if name.startswith('arquivos_anexos/'):
                        rel_path = name.replace('arquivos_anexos/', '', 1)
                        if rel_path:
                            dest_path = os.path.join(app.root_path, 'uploads', rel_path)
                            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                            with zf.open(name) as src, open(dest_path, 'wb') as dst:
                                dst.write(src.read())

                tabelas_ordem = ['usuarios', 'atendimentos', 'solicitacoes_visita', 'config_relatorio', 'audit_log', 'visita_contadores', 'visita_fotos']
                for tab in tabelas_ordem:
                    json_name = f"tabelas_json/dados_{tab}.json"
                    if json_name in zf.namelist():
                        with zf.open(json_name) as f:
                            rows = json.loads(f.read().decode('utf-8'))
                            n_inserted = _bulk_insert_table(tab, rows)
                            if n_inserted > 0:
                                total_restaurados += n_inserted
                                tabelas_afetadas.add(tab)

        elif filename.endswith('.db') or filename.endswith('.sqlite'):
            temp_db_path = os.path.join(BASE_DIR, 'temp_restore.db')
            arquivo.save(temp_db_path)
            src_conn = sqlite3.connect(temp_db_path)
            src_conn.row_factory = sqlite3.Row

            tabelas_ordem = ['usuarios', 'atendimentos', 'solicitacoes_visita', 'config_relatorio', 'audit_log', 'visita_contadores', 'visita_fotos']
            for tab in tabelas_ordem:
                try:
                    rows = [dict(r) for r in src_conn.execute(f"SELECT * FROM {tab}").fetchall()]
                    n_inserted = _bulk_insert_table(tab, rows)
                    if n_inserted > 0:
                        total_restaurados += n_inserted
                        tabelas_afetadas.add(tab)
                except Exception:
                    pass
            src_conn.close()
            if os.path.exists(temp_db_path):
                os.remove(temp_db_path)

        conn.commit()

        if _is_pg():
            for t in ['usuarios', 'atendimentos', 'solicitacoes_visita', 'audit_log', 'visita_fotos']:
                try:
                    _exec(conn, f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), COALESCE((SELECT MAX(id) FROM {t}), 1));")
                except Exception:
                    pass
            conn.commit()

        conn.close()
        audit('RESTAURAR_BACKUP', f"arquivo={filename} registros={total_restaurados}")
        flash(f'Restauração concluída com sucesso! {total_restaurados} registros restaurados em {len(tabelas_afetadas)} tabelas.', 'ok')
    except Exception as e:
        conn.close()
        flash(f'Erro ao restaurar backup: {str(e)}', 'erro')

    return redirect(url_for('central_backup'))


@app.route('/admin/config-relatorio', methods=['GET', 'POST'])
def config_relatorio():
    if session.get('perfil') != 'admin':
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        campos = [
            'coordenadora', 'setor_nome', 'endereco', 'email_setor',
            'territorio', 'texto_identificacao', 'texto_apresentacao',
            'rodape', 'municipio', 'email_admin_notificacao',
            'smtp_host', 'smtp_port', 'smtp_user', 'smtp_pass',
        ]
        for key, val in request.form.items():
            if key in campos or key.startswith('prazo_visita_'):
                val_strip = val.strip()
                set_config(key, val_strip)
        
        file = request.files.get('imagem_cabecalho')
        if file and file.filename:
            ext = os.path.splitext(file.filename)[1].lower()
            if ext in ('.png', '.jpg', '.jpeg', '.webp'):
                target_dir = os.path.join(app.root_path, 'static', 'report_assets')
                os.makedirs(target_dir, exist_ok=True)
                target_path = os.path.join(target_dir, 'image3.png')
                file.save(target_path)
            else:
                flash('Formato de imagem inválido. Use PNG, JPG ou JPEG.', 'erro')
                return redirect(url_for('config_relatorio'))

        audit('CONFIG_RELATORIO', 'configurações salvas')
        flash('Configurações salvas com sucesso!', 'ok')
        return redirect(url_for('config_relatorio'))
    cfg = get_config()
    return render_template('config_relatorio.html', cfg=cfg)


@app.route('/admin/testar-email', methods=['POST'])
def testar_email_smtp():
    if session.get('perfil') != 'admin':
        return redirect(url_for('dashboard'))
    cfg = get_config()
    destino = cfg.get('email_admin_notificacao') or cfg.get('email_setor') or 'setascadastrounico@gmail.com'
    assunto = "🧪 Teste de Notificação SMTP - Sistema CadÚnico"
    html = f"""
    <div style="font-family: Arial, sans-serif; padding:20px; border:1px solid #00883A; border-radius:8px; background:#FFFFFF;">
      <h3 style="color:#00542A; margin-top:0;">✅ Teste de E-mail Bem-Sucedido!</h3>
      <p>As configurações de e-mail SMTP do Sistema CadÚnico estão funcionando corretamente.</p>
      <p><strong>E-mail de Notificação do Administrador:</strong> <code>{destino}</code></p>
    </div>
    """
    sucesso, msg = _enviar_email_smtp(destino, assunto, html)
    if sucesso:
        flash(f"E-mail de teste enviado com sucesso para {destino}!", "ok")
    else:
        flash(f"Falha ao enviar e-mail de teste: {msg}", "erro")
    return redirect(url_for('config_relatorio'))


@app.route('/admin/usuarios/<int:uid>/resetar-tentativas', methods=['POST'])
def resetar_tentativas_usuario(uid):
    if session.get('perfil') != 'admin':
        return redirect(url_for('dashboard'))
    conn = get_db()
    u = _fetchone(conn, "SELECT * FROM usuarios WHERE id=?", (uid,))
    if not u:
        conn.close()
        flash('Usuário não encontrado.', 'erro')
        return redirect(url_for('admin_usuarios'))

    senha_provisoria = "Mudar@123"
    hash_provisorio = generate_password_hash(senha_provisoria)

    try:
        _exec(conn, "UPDATE usuarios SET senha=?, tentativas_login=0, bloqueado_ate=NULL, trocar_senha=1 WHERE id=?", (hash_provisorio, uid))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        _assegurar_colunas_usuarios_conn(conn)
        try:
            _exec(conn, "UPDATE usuarios SET senha=?, tentativas_login=0, bloqueado_ate=NULL, trocar_senha=1 WHERE id=?", (hash_provisorio, uid))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            _exec(conn, "UPDATE usuarios SET senha=?, tentativas_login=0, trocar_senha=1 WHERE id=?", (hash_provisorio, uid))
            conn.commit()
    conn.close()
    audit('RESETAR_SENHA_PROVISORIA', f"uid={uid} usuario={u['login']}")
    flash(f"A senha de {u['nome']} foi redefinida com sucesso para a senha provisória: {senha_provisoria}. Ao entrar no sistema com esta senha, o usuário será obrigado a cadastrar sua nova senha pessoal.", "ok")
    return redirect(url_for('admin_usuarios'))


@app.route('/admin/config-visita', methods=['GET', 'POST'])
def config_visita():
    if session.get('perfil') != 'admin':
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        campos = [
            'visita_titulo_doc', 'visita_subtitulo_doc',
            'visita_orientacao_texto', 'visita_assinatura_1',
            'visita_assinatura_2', 'visita_rodape_txt',
        ]
        for c in campos:
            val = request.form.get(c, '').strip()
            if val:
                set_config(c, val)
        audit('CONFIG_VISITA', 'modelo impresso da solicitação de visita atualizado')
        flash('Modelo impresso da solicitação de visita atualizado com sucesso!', 'ok')
        return redirect(url_for('config_visita'))
    cfg = get_config()
    return render_template('config_visita.html', cfg=cfg)


# ---------------------------------------------------------------------------
# Gestão da Folha do Bolsa Família (PBF)
# ---------------------------------------------------------------------------

@app.route('/admin/folha-pbf', methods=['GET', 'POST'])
@app.route('/admin/importar-folha-pbf', methods=['GET', 'POST'])
def importar_folha_pbf_view():
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso restrito à administração.', 'erro')
        return redirect(url_for('dashboard'))

    conn = get_db()
    if request.method == 'POST':
        arquivo = request.files.get('arquivo_csv')
        if not arquivo or not arquivo.filename:
            flash('Por favor, selecione um arquivo CSV da folha de pagamento.', 'erro')
            conn.close()
            return redirect(url_for('importar_folha_pbf_view'))

        import tempfile
        temp_dir = tempfile.gettempdir()
        temp_csv_path = os.path.join(temp_dir, f"folha_pbf_{int(time.time())}.csv")
        arquivo.save(temp_csv_path)

        try:
            from importar_folha_pbf import executar_importacao
            conn.close()
            sucesso = executar_importacao(temp_csv_path)
            if sucesso:
                audit('IMPORTACAO_LOTE_OFICIAL_CSV', f"arquivo={arquivo.filename} (Via Institucional Homologada SAGICAD)")
                flash('Base Oficial (Folha SIBEC / Consulta Qualificação CECAD) processada e importada com sucesso!', 'ok')
            else:
                flash('Falha ao processar o arquivo CSV. Verifique o formato.', 'erro')
        except Exception as e:
            flash(f'Erro durante a importação: {e}', 'erro')
        finally:
            try:
                if os.path.exists(temp_csv_path):
                    os.remove(temp_csv_path)
            except Exception:
                pass
        return redirect(url_for('importar_folha_pbf_view'))

    busca = request.args.get('busca', '').strip()
    total_familias_row = _fetchone(conn, "SELECT COUNT(*) as n FROM beneficiarios_pbf")
    total_familias = total_familias_row['n'] if total_familias_row else 0

    comp_row = _fetchone(conn, "SELECT competencia_folha FROM beneficiarios_pbf ORDER BY id DESC LIMIT 1")
    competencia_atual = comp_row.get('competencia_folha') if comp_row else '10/2026'

    total_ats_pbf_row = _fetchone(conn, "SELECT COUNT(*) as n FROM atendimentos WHERE beneficiario_pbf = 1")
    total_atendimentos_pbf = total_ats_pbf_row['n'] if total_ats_pbf_row else 0

    if busca:
        digits = ''.join(c for c in busca if c.isdigit())
        busca_param = f"%{busca.lower()}%"
        amostra_rows = _fetchall(conn,
            f"""SELECT * FROM beneficiarios_pbf
                WHERE REPLACE(REPLACE(REPLACE(cpf, '.', ''), '-', ''), ' ', '') LIKE {PH}
                   OR nis LIKE {PH}
                   OR codigo_familiar LIKE {PH}
                   OR LOWER(nome_rf) LIKE {PH}
                   OR LOWER(bairro) LIKE {PH}
                ORDER BY nome_rf ASC LIMIT 50""",
            (f"%{digits or busca}%", f"%{busca}%", f"%{busca}%", busca_param, busca_param)
        )
    else:
        amostra_rows = _fetchall(conn, "SELECT * FROM beneficiarios_pbf ORDER BY id DESC LIMIT 15")

    amostra_beneficiarios = [dict(r) for r in amostra_rows]
    conn.close()

    return render_template(
        'folha_pbf.html',
        total_familias=total_familias,
        competencia_atual=competencia_atual,
        total_atendimentos_pbf=total_atendimentos_pbf,
        amostra_beneficiarios=amostra_beneficiarios,
        busca=busca
    )


@app.route('/admin/folha-pbf/sincronizar', methods=['GET', 'POST'])
def sincronizar_pbf_atendimentos():
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso restrito.', 'erro')
        return redirect(url_for('dashboard'))

    conn = get_db()
    is_pg = _is_pg()
    ats = _fetchall(conn, "SELECT id, cpf FROM atendimentos")
    atualizados = 0

    for at in ats:
        cpf_at = ''.join(c for c in (at.get('cpf') or '') if c.isdigit())
        if cpf_at:
            fam = _fetchone(conn, f"SELECT valor_beneficio, nis, endereco FROM beneficiarios_pbf WHERE cpf = {PH} LIMIT 1", (cpf_at,))
            if fam:
                if is_pg:
                    _exec(conn,
                        "UPDATE atendimentos SET beneficiario_pbf=1, valor_beneficio_pbf=%s, nis=COALESCE(nis, %s), endereco=COALESCE(endereco, %s) WHERE id=%s",
                        (fam.get('valor_beneficio'), fam.get('nis'), fam.get('endereco'), at['id'])
                    )
                else:
                    _exec(conn,
                        "UPDATE atendimentos SET beneficiario_pbf=1, valor_beneficio_pbf=?, nis=COALESCE(nis, ?), endereco=COALESCE(endereco, ?) WHERE id=?",
                        (fam.get('valor_beneficio'), fam.get('nis'), fam.get('endereco'), at['id'])
                    )
                atualizados += 1

    conn.commit()
    conn.close()
    flash(f"Sincronização concluída: {atualizados} atendimentos vinculados como beneficiários do Bolsa Família!", "ok")
    return redirect(url_for('importar_folha_pbf_view'))


# ---------------------------------------------------------------------------
# Controle de Solicitações de Visita
# ---------------------------------------------------------------------------

@app.route('/visitas', methods=['GET'])
def painel_visitas():
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    uid = session['usuario_id']
    perfil = session.get('perfil')

    # ── Parâmetros de query ─────────────────────────────────────────────────
    status_filtro = request.args.get('status', '').strip()
    data_ini      = request.args.get('data_ini', '').strip()
    data_fim      = request.args.get('data_fim', '').strip()
    busca         = request.args.get('busca', '').strip()
    zona_filtro   = request.args.get('zona', '').strip()
    bairro_filtro = request.args.get('bairro', '').strip()
    pagina        = max(1, int(request.args.get('pagina', 1)))
    por_pagina    = 20

    # ── Filtro de acesso por perfil ─────────────────────────────────────────
    if perfil in ('admin', 'coordenador', 'assistente_social'):
        filtro_acesso  = ""
        params_acesso  = []
    else:
        filtro_acesso  = f"AND (sv.solicitante_id = {PH} OR sv.responsavel_id = {PH})"
        params_acesso  = [uid, uid]

    # ── Filtros opcionais ───────────────────────────────────────────────────
    filtro_status = ""
    params_status = []
    if status_filtro:
        if status_filtro in ('encaminhada_social', 'tecnica_social'):
            filtro_status = f"AND (sv.status = 'encaminhada_social' OR sv.tipo_competencia = 'tecnica_social')"
        elif status_filtro == 'Pendente':
            filtro_status = f"AND sv.status IN ('Pendente', 'encaminhada_social')"
        elif status_filtro == 'Realizada':
            filtro_status = f"AND sv.status IN ('Realizada', 'concluida_social')"
        else:
            filtro_status = f"AND sv.status = {PH}"
            params_status = [status_filtro]

    filtro_data = ""
    params_data = []
    if data_ini and data_fim:
        filtro_data = f"AND sv.criado_em BETWEEN {PH} AND {PH}"
        params_data = [data_ini, data_fim + 'T23:59:59']
    elif data_ini:
        filtro_data = f"AND sv.criado_em >= {PH}"
        params_data = [data_ini]
    elif data_fim:
        filtro_data = f"AND sv.criado_em <= {PH}"
        params_data = [data_fim + 'T23:59:59']

    filtro_busca = ""
    params_busca = []
    if busca:
        filtro_busca = f"AND (sv.cpf_rf LIKE {PH} OR LOWER(sv.nome_rf) LIKE LOWER({PH}) OR sv.numero_vd LIKE {PH} OR CAST(sv.id AS TEXT) LIKE {PH})"
        params_busca = [f"%{busca}%", f"%{busca}%", f"%{busca}%", f"%{busca}%"]

    filtro_zona = ""
    params_zona = []
    if zona_filtro:
        filtro_zona = f"AND sv.zona = {PH}"
        params_zona = [zona_filtro]

    filtro_bairro = ""
    params_bairro = []
    if bairro_filtro:
        filtro_bairro = f"AND LOWER(sv.bairro) LIKE LOWER({PH})"
        params_bairro = [f"%{bairro_filtro}%"]

    # ── Monta WHERE completo ────────────────────────────────────────────────
    where = f"WHERE 1=1 {filtro_acesso} {filtro_status} {filtro_data} {filtro_busca} {filtro_zona} {filtro_bairro}"
    params_where = params_acesso + params_status + params_data + params_busca + params_zona + params_bairro

    # ── Contagem total filtrada ─────────────────────────────────────────────
    total_filtrado = _fetchone(conn,
        f"""SELECT COUNT(*) as n
            FROM solicitacoes_visita sv
            {where}""",
        params_where
    )['n']

    # ── Paginação ───────────────────────────────────────────────────────────
    offset        = (pagina - 1) * por_pagina
    total_paginas = max(1, (total_filtrado + por_pagina - 1) // por_pagina)

    cfg = get_config()

    # ── Buscar todas as pendentes para calcular total de atrasadas em todo o acervo
    where_acesso = f"WHERE 1=1 {filtro_acesso}"
    visitas_pendentes_all = _fetchall(conn,
        f"""SELECT sv.* FROM solicitacoes_visita sv {where_acesso} AND sv.status IN ('Pendente', 'encaminhada_social')""",
        params_acesso
    )
    _, total_visitas_atrasadas = _processar_sla_visitas(visitas_pendentes_all, cfg)

    # ── Se o filtro de status for "Atrasada" ou "Pendente_No_Prazo", busca todas as pendentes e filtra por SLA
    if status_filtro in ('Atrasada', 'Pendente_No_Prazo'):
        visitas_raw = _fetchall(conn,
            f"""SELECT sv.id AS id, sv.cpf_rf, sv.nome_rf, sv.logradouro, sv.numero, sv.complemento, sv.bairro, sv.referencia, sv.zona, sv.motivo, sv.data_realizada, sv.status, sv.solicitante_id, sv.responsavel_id, sv.observacoes, sv.motivo_cancelamento, sv.anexo_url, sv.anexo_nome, sv.atendimento_id, sv.criado_em, sv.atualizado_em, sv.parecer_tecnico_txt, sv.numero_vd, sv.parecer_as_url, sv.parecer_as_nome, sv.telefone1, sv.telefone2,
                       sv.tipo_competencia, sv.motivo_encaminhamento, sv.parecer_social, sv.atribuido_para, sv.data_encaminhamento,
                       sol.nome AS solicitante_nome, res.nome AS responsavel_nome, res.perfil AS responsavel_perfil
                FROM solicitacoes_visita sv
                JOIN usuarios sol ON sv.solicitante_id = sol.id
                LEFT JOIN usuarios res ON sv.responsavel_id = res.id
                {where_acesso} AND sv.status IN ('Pendente', 'encaminhada_social')
                ORDER BY sv.criado_em DESC""",
            params_acesso
        )
        visitas_proc, _ = _processar_sla_visitas(visitas_raw, cfg)
        if status_filtro == 'Atrasada':
            visitas = [v for v in visitas_proc if v['atrasada']]
        else:
            visitas = [v for v in visitas_proc if not v['atrasada']]
        total_filtrado = len(visitas)
        total_paginas = max(1, (total_filtrado + por_pagina - 1) // por_pagina)
        visitas = visitas[(pagina - 1) * por_pagina : pagina * por_pagina]
    else:
        visitas_raw = _fetchall(conn,
            f"""SELECT sv.id AS id, sv.cpf_rf, sv.nome_rf, sv.logradouro, sv.numero, sv.complemento, sv.bairro, sv.referencia, sv.zona, sv.motivo, sv.data_realizada, sv.status, sv.solicitante_id, sv.responsavel_id, sv.observacoes, sv.motivo_cancelamento, sv.anexo_url, sv.anexo_nome, sv.atendimento_id, sv.criado_em, sv.atualizado_em, sv.parecer_tecnico_txt, sv.numero_vd, sv.parecer_as_url, sv.parecer_as_nome, sv.telefone1, sv.telefone2,
                       sv.tipo_competencia, sv.motivo_encaminhamento, sv.parecer_social, sv.atribuido_para, sv.data_encaminhamento,
                       sol.nome  AS solicitante_nome,
                       res.nome  AS responsavel_nome,
                       res.perfil AS responsavel_perfil
                FROM solicitacoes_visita sv
                JOIN usuarios sol ON sv.solicitante_id = sol.id
                LEFT JOIN usuarios res ON sv.responsavel_id = res.id
                {where}
                ORDER BY sv.criado_em DESC
                LIMIT {PH} OFFSET {PH}""",
            params_where + [por_pagina, offset]
        )
        visitas, _ = _processar_sla_visitas(visitas_raw, cfg)

    # ── Contadores por status ───────────────────────────────────────────────
    contadores_rows = _fetchall(conn,
        f"""SELECT sv.status, COUNT(*) as total
            FROM solicitacoes_visita sv
            {where_acesso}
            GROUP BY sv.status""",
        params_acesso
    )
    contadores = {'Pendente': 0, 'Em Andamento': 0, 'Realizada': 0, 'Cancelada': 0, 'encaminhada_social': 0, 'concluida_social': 0}
    for row in contadores_rows:
        if row['status'] in contadores:
            contadores[row['status']] = row['total']

    # Contagem de visitas técnicas de Serviço Social
    total_tecnicas_encaminhadas = _fetchone(conn,
        f"""SELECT COUNT(*) as n FROM solicitacoes_visita sv
            {where_acesso} AND (sv.status='encaminhada_social' OR sv.tipo_competencia='tecnica_social')""",
        params_acesso
    )['n']
    contadores['encaminhada_social'] = total_tecnicas_encaminhadas

    # Se concluida_social somar em Realizadas para coerência
    if contadores.get('concluida_social'):
        contadores['Realizada'] = contadores.get('Realizada', 0) + contadores.get('concluida_social', 0)

    # Diferencia Pendentes (Dentro do Prazo) de Atrasadas (Fora do Prazo SLA)
    total_pendentes_bruto = len(visitas_pendentes_all)
    total_pendentes_no_prazo = max(0, total_pendentes_bruto - total_visitas_atrasadas)
    contadores['Pendente_No_Prazo'] = total_pendentes_no_prazo

    # ── Lista de Assistentes Sociais (para modal de encaminhamento rápido) ───
    assistentes_sociais = _get_assistentes_sociais(conn)

    # ── Lista de usuários (apenas para admin) ───────────────────────────────
    usuarios = []
    if perfil == 'admin':
        usuarios = _fetchall(conn, "SELECT id, nome FROM usuarios ORDER BY nome")

    conn.close()

    filtros = {
        'status':   status_filtro,
        'data_ini': data_ini,
        'data_fim': data_fim,
        'busca':    busca,
        'zona':     zona_filtro,
        'bairro':   bairro_filtro,
    }

    return render_template(
        'painel_visitas.html',
        visitas=visitas,
        pagina=pagina,
        total_paginas=total_paginas,
        total_filtrado=total_filtrado,
        filtros=filtros,
        contadores=contadores,
        total_visitas_atrasadas=total_visitas_atrasadas,
        total_tecnicas_encaminhadas=total_tecnicas_encaminhadas,
        assistentes_sociais=assistentes_sociais,
        usuarios=usuarios,
    )


@app.route('/visitas/<int:visita_id>', methods=['GET'])
def detalhe_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    uid = session['usuario_id']
    perfil = session.get('perfil')

    # Busca a solicitação; se não existir, flash de erro e redireciona
    visita = _fetchone(conn,
        f"SELECT * FROM solicitacoes_visita WHERE id={PH}",
        (visita_id,)
    )
    if not visita:
        conn.close()
        flash('Solicitação não encontrada.', 'erro')
        return redirect(url_for('painel_visitas'))

    # Verifica permissão: entrevistador só acessa se for solicitante ou responsável
    if perfil not in ('admin', 'assistente_social'):
        if visita['solicitante_id'] != uid and visita['responsavel_id'] != uid:
            conn.close()
            flash('Acesso negado.', 'erro')
            return redirect(url_for('painel_visitas'))

    # Busca dados do solicitante e do responsável
    solicitante = _fetchone(conn,
        f"SELECT * FROM usuarios WHERE id={PH}",
        (visita['solicitante_id'],)
    )
    responsavel = None
    if visita['responsavel_id']:
        responsavel = _fetchone(conn,
            f"SELECT * FROM usuarios WHERE id={PH}",
            (visita['responsavel_id'],)
        )

    # Calcula flags de permissão
    STATUS_TERMINAIS = ('Realizada', 'Cancelada', 'Não Localizada')
    status_nao_terminal = visita['status'] not in STATUS_TERMINAIS
    tem_permissao = (perfil in ('admin', 'assistente_social')) or (
        visita['solicitante_id'] == uid or visita['responsavel_id'] == uid
    )
    pode_editar = status_nao_terminal and tem_permissao
    pode_excluir = perfil == 'admin'
    pode_registrar_resultado = status_nao_terminal and tem_permissao

    # Busca fotos da residência
    fotos = _fetchall(conn,
        f"SELECT * FROM visita_fotos WHERE solicitacao_id={PH} ORDER BY criado_em",
        (visita_id,)
    )

    # Busca histórico de auditoria para esta solicitação
    historico = _fetchall(conn,
        f"SELECT * FROM audit_log WHERE detalhe LIKE {PH} ORDER BY criado_em ASC",
        (f"%id={visita_id}%",)
    )

    # Busca lista de Assistentes Sociais para direcionamento rápido
    assistentes_sociais = _get_assistentes_sociais(conn)

    conn.close()

    return render_template(
        'detalhe_visita.html',
        visita=visita,
        solicitante=solicitante,
        responsavel=responsavel,
        pode_editar=pode_editar,
        pode_excluir=pode_excluir,
        pode_registrar_resultado=pode_registrar_resultado,
        fotos=fotos,
        historico=historico,
        assistentes_sociais=assistentes_sociais,
    )


@app.route('/visitas/<int:visita_id>/direcionar-as', methods=['POST'])
@app.route('/visitas/<int:visita_id>/encaminhar-social', methods=['POST'])
def direcionar_visita_as(visita_id):
    """Permite que o entrevistador ou admin direcione/encaminhe uma visita técnica para a Assistente Social (Rosicláudia / Serviço Social)."""
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    uid = session['usuario_id']
    perfil = session.get('perfil')

    try:
        visita = _fetchone(conn, f"SELECT * FROM solicitacoes_visita WHERE id={PH}", (visita_id,))
        if not visita:
            conn.close()
            flash('Solicitação não encontrada.', 'erro')
            return redirect(url_for('painel_visitas'))

        if perfil not in ('admin', 'assistente_social') and str(visita.get('solicitante_id')) != str(uid) and str(visita.get('responsavel_id')) != str(uid):
            conn.close()
            flash('Acesso negado.', 'erro')
            return redirect(url_for('painel_visitas'))

        if visita.get('status') in ('Realizada', 'concluida_social', 'Cancelada', 'Não Localizada'):
            conn.close()
            flash('Esta solicitação não pode ser redirecionada pois já foi finalizada.', 'erro')
            return redirect(url_for('detalhe_visita', visita_id=visita_id))

        as_id = request.form.get('assistente_social_id', '').strip() or request.form.get('atribuido_para', '').strip()
        motivo_encaminhamento = request.form.get('motivo_encaminhamento', '').strip() or request.form.get('motivo', '').strip() or None

        p1, p2 = '%rosiclaudia%', '%rosicláudia%'
        if not as_id:
            as_user = _fetchone(conn, f"SELECT id, nome FROM usuarios WHERE LOWER(nome) LIKE {PH} OR LOWER(nome) LIKE {PH} LIMIT 1", (p1, p2))
            if not as_user:
                as_user = _fetchone(conn, "SELECT id, nome FROM usuarios WHERE perfil='assistente_social' LIMIT 1")
        else:
            try:
                as_id_int = int(as_id)
                as_user = _fetchone(conn, f"SELECT id, nome FROM usuarios WHERE id={PH}", (as_id_int,))
            except Exception:
                as_user = _fetchone(conn, f"SELECT id, nome FROM usuarios WHERE LOWER(nome) LIKE {PH} OR LOWER(nome) LIKE {PH} LIMIT 1", (p1, p2))

        if not as_user:
            conn.close()
            flash('Assistente Social não encontrada ou não cadastrada.', 'erro')
            return redirect(url_for('detalhe_visita', visita_id=visita_id))

        agora = datetime.now(_TZ_BELEM).isoformat()
        as_user_id = int(as_user['id'])

        # Executa a atualização com proteção e auto-migração de colunas
        try:
            _exec(conn,
                f"""UPDATE solicitacoes_visita
                   SET responsavel_id={PH}, atribuido_para={PH}, tipo_competencia='tecnica_social',
                       motivo_encaminhamento={PH}, data_encaminhamento={PH}, status='encaminhada_social',
                       atualizado_em={PH}
                   WHERE id={PH}""",
                (as_user_id, as_user_id, motivo_encaminhamento, agora, agora, visita_id)
            )
        except Exception as ex_up:
            app.logger.warning(f"[ENCAMINHAR_AS] Tentando fallback de colunas: {ex_up}")
            try:
                conn.rollback()
            except Exception:
                pass
            if _is_pg():
                for c_sql in [
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS tipo_competencia TEXT DEFAULT 'cadastral'",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS motivo_encaminhamento TEXT",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_social TEXT",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS atribuido_para INTEGER",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS data_encaminhamento TEXT",
                ]:
                    try:
                        cur_f = conn.cursor()
                        cur_f.execute(c_sql)
                        conn.commit()
                    except Exception:
                        pass
            _exec(conn,
                f"""UPDATE solicitacoes_visita
                   SET responsavel_id={PH}, atribuido_para={PH}, tipo_competencia='tecnica_social',
                       motivo_encaminhamento={PH}, data_encaminhamento={PH}, status='encaminhada_social',
                       atualizado_em={PH}
                   WHERE id={PH}""",
                (as_user_id, as_user_id, motivo_encaminhamento, agora, agora, visita_id)
            )

        num_vd = visita.get('numero_vd') or f"#{visita_id}"
        nome_rf = visita.get('nome_rf') or 'Família'
        bairro = visita.get('bairro') or ''

        # Dispara notificação para a Assistente Social
        if str(as_user_id) != str(uid):
            try:
                _criar_notificacao(
                    conn,
                    usuario_id=as_user_id,
                    titulo=f"Visita Técnica Encaminhada ({num_vd})",
                    mensagem=f"O entrevistador {session.get('usuario_nome', 'Entrevistador')} encaminhou a visita técnica de {nome_rf} ({bairro}) para você. Motivo: {motivo_encaminhamento or 'Avaliação Social'}.",
                    link=url_for('detalhe_visita', visita_id=visita_id),
                    tipo="visita_atribuida"
                )
            except Exception:
                pass

        conn.commit()
        conn.close()

        try:
            audit('VISITA_ENCAMINHADA_SOCIAL', f"id={visita_id} as_id={as_user_id} as_nome={as_user.get('nome')} motivo={motivo_encaminhamento}")
        except Exception:
            pass

        flash(f"Visita {num_vd} encaminhada com sucesso para a Assistente Social {as_user.get('nome')}!", 'ok')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    except Exception as ex_main:
        app.logger.error(f"[DIRECIONAR_AS] Erro ao encaminhar visita: {ex_main}", exc_info=True)
        try:
            conn.rollback()
            conn.close()
        except Exception:
            pass
        flash(f"Atenção ao encaminhar visita: {ex_main}", 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))


@app.route('/visitas/<int:visita_id>/parecer-tecnico', methods=['POST'])
def emitir_parecer_tecnico_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    try:
        visita = _fetchone(conn, f"SELECT * FROM solicitacoes_visita WHERE id={PH}", (visita_id,))
        if not visita:
            conn.close()
            flash('Solicitação não encontrada.', 'erro')
            return redirect(url_for('painel_visitas'))

        parecer_txt = request.form.get('parecer_tecnico_txt', '').strip() or request.form.get('parecer_social', '').strip()
        if not parecer_txt:
            conn.close()
            flash('Por favor, informe o texto do Parecer Técnico Assistencial.', 'erro')
            return redirect(url_for('detalhe_visita', visita_id=visita_id))

        agora = datetime.now(_TZ_BELEM).isoformat()
        hoje_str = date.today().isoformat()

        cpf_rf  = visita['cpf_rf']
        nome_rf = visita['nome_rf']
        atendimento_id = visita['atendimento_id']

        if not atendimento_id:
            try:
                if _USE_PG:
                    cur = _exec(conn,
                        """INSERT INTO atendimentos
                            (data, cpf, nome_rf, origem, tipos, usuario_id, criado_em, bairro)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (hoje_str, cpf_rf, nome_rf,
                         'Visita Domiciliar', 'Visita Domiciliar', session['usuario_id'], agora, visita['bairro'])
                    )
                    atendimento_id = cur.fetchone()['id']
                else:
                    _exec(conn,
                        """INSERT INTO atendimentos
                            (data, cpf, nome_rf, origem, tipos, usuario_id, criado_em, bairro)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (hoje_str, cpf_rf, nome_rf,
                         'Visita Domiciliar', 'Visita Domiciliar', session['usuario_id'], agora, visita['bairro'])
                    )
                    atendimento_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            except Exception as e:
                app.logger.warning(f"[PARECER] Erro ao criar atendimento para parecer: {e}")

        try:
            _exec(conn,
                f"""UPDATE solicitacoes_visita
                   SET parecer_tecnico_txt={PH}, parecer_social={PH},
                       status='concluida_social', data_realizada={PH}, responsavel_id={PH}, atribuido_para={PH},
                       atendimento_id={PH}, atualizado_em={PH}
                   WHERE id={PH}""",
                (parecer_txt, parecer_txt, hoje_str, session['usuario_id'], session['usuario_id'], atendimento_id, agora, visita_id)
            )
        except Exception as ex_up_par:
            app.logger.warning(f"[PARECER] Fallback de colunas: {ex_up_par}")
            try:
                conn.rollback()
            except Exception:
                pass
            if _is_pg():
                for c_sql in [
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS tipo_competencia TEXT DEFAULT 'cadastral'",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS motivo_encaminhamento TEXT",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_social TEXT",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS atribuido_para INTEGER",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS data_encaminhamento TEXT",
                ]:
                    try:
                        cur_f = conn.cursor()
                        cur_f.execute(c_sql)
                        conn.commit()
                    except Exception:
                        pass
            _exec(conn,
                f"""UPDATE solicitacoes_visita
                   SET parecer_tecnico_txt={PH}, parecer_social={PH},
                       status='concluida_social', data_realizada={PH}, responsavel_id={PH}, atribuido_para={PH},
                       atendimento_id={PH}, atualizado_em={PH}
                   WHERE id={PH}""",
                (parecer_txt, parecer_txt, hoje_str, session['usuario_id'], session['usuario_id'], atendimento_id, agora, visita_id)
            )

        # Notifica o entrevistador que solicitou a visita
        num_vd = visita['numero_vd'] or f"#{visita_id}"
        solicitante_id = visita['solicitante_id']
        if solicitante_id and str(solicitante_id) != str(session.get('usuario_id')):
            try:
                _criar_notificacao(
                    conn,
                    usuario_id=int(solicitante_id),
                    titulo=f"Visita Concluída ({num_vd})",
                    mensagem=f"A Assistente Social {session.get('usuario_nome', 'Assistente Social')} registrou o parecer técnico social da visita para {nome_rf}.",
                    link=url_for('detalhe_visita', visita_id=visita_id),
                    tipo="visita_concluida"
                )
            except Exception:
                pass

        conn.commit()
        conn.close()

        try:
            audit('PARECER_TECNICO_EMITIDO', f"id={visita_id} por {session['usuario_nome']}")
        except Exception:
            pass

        flash('Parecer Técnico Assistencial registrado e visita concluída com sucesso!', 'ok')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    except Exception as ex_main:
        app.logger.error(f"[PARECER] Erro ao emitir parecer: {ex_main}", exc_info=True)
        try:
            conn.rollback()
            conn.close()
        except Exception:
            pass
        flash(f"Atenção ao registrar parecer: {ex_main}", 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))


@app.route('/visitas/<int:visita_id>/editar', methods=['GET', 'POST'])
def editar_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    uid = session['usuario_id']
    perfil = session.get('perfil')

    STATUS_TERMINAIS = ('Realizada', 'Cancelada', 'Não Localizada')

    # Busca a solicitação; se não existir, flash de erro e redireciona
    visita = _fetchone(conn,
        "SELECT * FROM solicitacoes_visita WHERE id=?",
        (visita_id,)
    )
    if not visita:
        conn.close()
        flash('Solicitação não encontrada.', 'erro')
        return redirect(url_for('painel_visitas'))

    # Verifica permissão: entrevistador só edita se for solicitante ou responsável
    if perfil not in ('admin', 'assistente_social'):
        if visita['solicitante_id'] != uid and visita['responsavel_id'] != uid:
            conn.close()
            flash('Acesso negado.', 'erro')
            return redirect(url_for('painel_visitas'))

    # Assistentes Sociais cadastradas
    assistentes_sociais = _get_assistentes_sociais(conn)

    # Admin pode atribuir qualquer usuário
    usuarios = []
    if perfil == 'admin':
        usuarios = _fetchall(conn, "SELECT id, nome, perfil FROM usuarios ORDER BY nome")

    if request.method == 'POST':
        # Verifica status terminal antes de processar POST
        if visita['status'] in STATUS_TERMINAIS:
            conn.close()
            flash('Esta solicitação não pode ser editada pois já foi finalizada.', 'erro')
            return redirect(url_for('detalhe_visita', visita_id=visita_id))

        nome_rf       = request.form.get('nome_rf', '').strip()
        logradouro    = request.form.get('logradouro', '').strip()
        numero        = request.form.get('numero', '').strip()
        complemento   = request.form.get('complemento', '').strip() or None
        bairro        = request.form.get('bairro', '').strip()
        referencia    = request.form.get('referencia', '').strip() or None
        zona          = request.form.get('zona', 'Urbana').strip()
        motivo        = request.form.get('motivo', '').strip()
        observacoes   = request.form.get('observacoes', '').strip() or None
        telefone1     = request.form.get('telefone1', '').strip() or None
        telefone2     = request.form.get('telefone2', '').strip() or None
        parecer_tecnico_txt = request.form.get('parecer_tecnico_txt', '').strip() or None

        atribuir_as = request.form.get('atribuir_as') == '1'
        as_id_escolhida = request.form.get('assistente_social_id', '').strip() or None
        motivo_encaminhamento = request.form.get('motivo_encaminhamento', '').strip() or None

        responsavel_id = visita['responsavel_id']
        responsavel_anterior = visita['responsavel_id']

        if atribuir_as:
            if as_id_escolhida:
                responsavel_id = as_id_escolhida
            elif assistentes_sociais:
                responsavel_id = str(assistentes_sociais[0]['id'])
        elif perfil == 'admin' and request.form.get('responsavel_id') is not None:
            responsavel_id = request.form.get('responsavel_id', '').strip() or None
        elif not atribuir_as:
            # Se o usuário desmarcou o direcionamento para AS, volta a atribuir ao entrevistador/solicitante
            responsavel_id = visita['solicitante_id'] or str(session['usuario_id'])

        # Upload de novo anexo (se fornecido)
        anexo_url  = visita['anexo_url']
        anexo_nome = visita['anexo_nome']
        arquivo = request.files.get('anexo')
        if arquivo and arquivo.filename:
            url_nova, nome_orig = _upload_anexo(arquivo, pasta='visitas')
            if url_nova:
                anexo_url  = url_nova
                anexo_nome = nome_orig

        form = {
            'nome_rf': nome_rf,
            'logradouro': logradouro,
            'numero': numero,
            'complemento': complemento or '',
            'bairro': bairro,
            'referencia': referencia or '',
            'zona': zona,
            'motivo': motivo,
            'atribuir_as': '1' if atribuir_as else '0',
            'assistente_social_id': as_id_escolhida or '',
            'motivo_encaminhamento': motivo_encaminhamento or '',
            'responsavel_id': responsavel_id,
            'observacoes': observacoes or '',
            'parecer_tecnico_txt': parecer_tecnico_txt or '',
        }

        erros = []
        if not nome_rf:
            erros.append('Nome do RF é obrigatório.')
        if not logradouro:
            erros.append('Logradouro é obrigatório.')
        if not numero:
            erros.append('Número é obrigatório.')
        if not bairro:
            erros.append('Bairro é obrigatório.')
        if not motivo:
            erros.append('Motivo é obrigatório.')

        if erros:
            conn.close()
            return render_template('editar_visita.html',
                                   visita=visita, erros=erros,
                                   form=form, usuarios=usuarios, assistentes_sociais=assistentes_sociais)

        agora = datetime.now(_TZ_BELEM).isoformat()
        tipo_competencia = 'tecnica_social' if atribuir_as else 'cadastral'
        atribuido_para = responsavel_id if atribuir_as else None
        data_encaminhamento = (visita['data_encaminhamento'] or agora) if atribuir_as else None
        status_atual = visita['status']
        if atribuir_as and status_atual == 'Pendente':
            status_atual = 'encaminhada_social'
        elif not atribuir_as and status_atual == 'encaminhada_social':
            status_atual = 'Pendente'

        try:
            _exec(conn,
                f"""UPDATE solicitacoes_visita
                   SET nome_rf={PH}, logradouro={PH}, numero={PH}, complemento={PH}, bairro={PH},
                       referencia={PH}, zona={PH}, motivo={PH},
                       responsavel_id={PH}, observacoes={PH}, anexo_url={PH}, anexo_nome={PH},
                       parecer_tecnico_txt={PH},
                       telefone1={PH}, telefone2={PH},
                       tipo_competencia={PH}, motivo_encaminhamento={PH}, atribuido_para={PH}, data_encaminhamento={PH}, status={PH},
                       atualizado_em={PH}
                   WHERE id={PH}""",
                (nome_rf, logradouro, numero, complemento, bairro,
                 referencia, zona, motivo,
                 responsavel_id, observacoes, anexo_url, anexo_nome,
                 parecer_tecnico_txt,
                 telefone1, telefone2,
                 tipo_competencia, motivo_encaminhamento, atribuido_para, data_encaminhamento, status_atual,
                 agora, visita_id)
            )
        except Exception as ex_ed:
            app.logger.warning(f"[EDITAR_VISITA] Fallback de colunas: {ex_ed}")
            try:
                conn.rollback()
            except Exception:
                pass
            if _is_pg():
                for c_sql in [
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS tipo_competencia TEXT DEFAULT 'cadastral'",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS motivo_encaminhamento TEXT",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_social TEXT",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS atribuido_para INTEGER",
                    "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS data_encaminhamento TEXT",
                ]:
                    try:
                        cur_f = conn.cursor()
                        cur_f.execute(c_sql)
                        conn.commit()
                    except Exception:
                        pass
            _exec(conn,
                f"""UPDATE solicitacoes_visita
                   SET nome_rf={PH}, logradouro={PH}, numero={PH}, complemento={PH}, bairro={PH},
                       referencia={PH}, zona={PH}, motivo={PH},
                       responsavel_id={PH}, observacoes={PH}, anexo_url={PH}, anexo_nome={PH},
                       parecer_tecnico_txt={PH},
                       telefone1={PH}, telefone2={PH},
                       tipo_competencia={PH}, motivo_encaminhamento={PH}, atribuido_para={PH}, data_encaminhamento={PH}, status={PH},
                       atualizado_em={PH}
                   WHERE id={PH}""",
                (nome_rf, logradouro, numero, complemento, bairro,
                 referencia, zona, motivo,
                 responsavel_id, observacoes, anexo_url, anexo_nome,
                 parecer_tecnico_txt,
                 telefone1, telefone2,
                 tipo_competencia, motivo_encaminhamento, atribuido_para, data_encaminhamento, status_atual,
                 agora, visita_id)
            )

        # Se foi direcionada para uma Assistente Social, dispara notificação
        num_vd = visita['numero_vd'] or f"#{visita_id}"
        if responsavel_id and str(responsavel_id) != str(responsavel_anterior) and any(str(a['id']) == str(responsavel_id) for a in assistentes_sociais):
            if str(responsavel_id) != str(session.get('usuario_id')):
                try:
                    _criar_notificacao(
                        conn,
                        usuario_id=int(responsavel_id),
                        titulo=f"Visita Redirecionada ({num_vd})",
                        mensagem=f"O entrevistador {session.get('usuario_nome', 'Entrevistador')} direcionou a visita técnica de {nome_rf} ({bairro}) para você. Motivo: {motivo_encaminhamento or 'Avaliação Social'}.",
                        link=url_for('detalhe_visita', visita_id=visita_id),
                        tipo="visita_atribuida"
                    )
                except Exception:
                    pass

        conn.commit()
        conn.close()
        try:
            audit('VISITA_EDITADA', f"id={visita_id} editado por {session['usuario_nome']}")
        except Exception:
            pass
        flash('Solicitação atualizada com sucesso!', 'ok')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    # GET — verifica status terminal antes de exibir o formulário
    if visita['status'] in STATUS_TERMINAIS:
        conn.close()
        flash('Esta solicitação não pode ser editada pois já foi finalizada.', 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    # Pré-preenche o formulário com os dados atuais
    is_as_responsavel = (visita['tipo_competencia'] == 'tecnica_social') or any(str(a['id']) == str(visita['responsavel_id']) for a in assistentes_sociais) if visita['responsavel_id'] else False
    form = {
        'nome_rf':             visita['nome_rf'],
        'logradouro':          visita['logradouro'] or '',
        'numero':              visita['numero'] or '',
        'complemento':         visita['complemento'] or '',
        'bairro':              visita['bairro'] or '',
        'referencia':          visita['referencia'] or '',
        'zona':                visita['zona'] or 'Urbana',
        'motivo':              visita['motivo'],
        'atribuir_as':         '1' if is_as_responsavel else '0',
        'assistente_social_id': str(visita['responsavel_id'] or visita['atribuido_para'] or '') if is_as_responsavel else '',
        'motivo_encaminhamento': visita['motivo_encaminhamento'] or '',
        'responsavel_id':      visita['responsavel_id'],
        'observacoes':         visita['observacoes'] or '',
        'parecer_tecnico_txt': visita['parecer_tecnico_txt'] or '',
    }

    conn.close()
    return render_template('editar_visita.html',
                           visita=visita, erros=[], form=form, usuarios=usuarios, assistentes_sociais=assistentes_sociais)


@app.route('/visitas/nova', methods=['GET', 'POST'])
def nova_visita():
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    erros = []
    form = {}

    # Assistentes Sociais cadastradas no sistema (com prioridade dinâmica para Rosicláudia)
    assistentes_sociais = _get_assistentes_sociais(conn)

    # Admin pode atribuir qualquer usuário
    usuarios = []
    if session.get('perfil') == 'admin':
        usuarios = _fetchall(conn, "SELECT id, nome, perfil FROM usuarios ORDER BY nome")

    if request.method == 'POST':
        cpf_rf      = request.form.get('cpf_rf', '').strip()
        nome_rf     = request.form.get('nome_rf', '').strip()
        logradouro  = request.form.get('logradouro', '').strip()
        numero      = request.form.get('numero', '').strip()
        complemento = request.form.get('complemento', '').strip() or None
        bairro      = request.form.get('bairro', '').strip()
        referencia  = request.form.get('referencia', '').strip() or None
        zona        = request.form.get('zona', 'Urbana').strip()
        motivo      = request.form.get('motivo', '').strip()
        motivo_especificado = request.form.get('motivo_especificado', '').strip() or None
        
        atribuir_as = request.form.get('atribuir_as') == '1'
        as_id_escolhida = request.form.get('assistente_social_id', '').strip() or None
        motivo_encaminhamento = request.form.get('motivo_encaminhamento', '').strip() or None
        responsavel_id = None

        if atribuir_as:
            if as_id_escolhida:
                responsavel_id = as_id_escolhida
            elif assistentes_sociais:
                responsavel_id = str(assistentes_sociais[0]['id'])
        elif session.get('perfil') == 'admin' and request.form.get('responsavel_id'):
            responsavel_id = request.form.get('responsavel_id').strip()
        elif session.get('perfil') != 'admin':
            responsavel_id = str(session['usuario_id'])

        observacoes = request.form.get('observacoes', '').strip() or None
        telefone1   = request.form.get('telefone1', '').strip() or None
        telefone2   = request.form.get('telefone2', '').strip() or None

        # Se motivo for "Outro", usa o campo especificado
        motivo_final = motivo_especificado if motivo == 'Outro' and motivo_especificado else motivo

        # Upload de anexo (opcional)
        anexo_url  = None
        anexo_nome = None
        arquivo = request.files.get('anexo')
        if arquivo and arquivo.filename:
            anexo_url, anexo_nome = _upload_anexo(arquivo, pasta='visitas')

        form = {
            'cpf_rf': cpf_rf,
            'nome_rf': nome_rf,
            'logradouro': logradouro,
            'numero': numero,
            'complemento': complemento or '',
            'bairro': bairro,
            'referencia': referencia or '',
            'zona': zona,
            'motivo': motivo,
            'atribuir_as': '1' if atribuir_as else '0',
            'assistente_social_id': as_id_escolhida or '',
            'motivo_encaminhamento': motivo_encaminhamento or '',
            'responsavel_id': responsavel_id or '',
            'observacoes': observacoes or '',
            'telefone1': telefone1 or '',
            'telefone2': telefone2 or '',
        }

        # Validações
        if not cpf_rf:
            erros.append('CPF do RF é obrigatório.')
        elif not validar_cpf(cpf_rf):
            erros.append('CPF inválido — verifique os dígitos.')

        if not nome_rf:
            erros.append('Nome do RF é obrigatório.')
        if not logradouro:
            erros.append('Logradouro é obrigatório.')
        if not numero:
            erros.append('Número é obrigatório.')
        if not bairro:
            erros.append('Bairro é obrigatório.')
        if not motivo:
            erros.append('Motivo é obrigatório.')

        ano_belem = datetime.now(_TZ_BELEM).year

        if not erros:
            agora = datetime.now(_TZ_BELEM).isoformat()
            tipo_competencia = 'tecnica_social' if atribuir_as else 'cadastral'
            status_inicial = 'encaminhada_social' if atribuir_as else 'Pendente'
            data_encaminhamento = agora if atribuir_as else None
            atribuido_para = responsavel_id if atribuir_as else None

            try:
                numero_vd = _gerar_numero_vd(conn, ano_belem)
                if _USE_PG:
                    try:
                        cur = _exec(conn,
                            """INSERT INTO solicitacoes_visita
                                (cpf_rf, nome_rf, logradouro, numero, complemento, bairro,
                                 referencia, zona, motivo, status, solicitante_id,
                                 responsavel_id, observacoes, anexo_url, anexo_nome,
                                 telefone1, telefone2, tipo_competencia, motivo_encaminhamento,
                                 atribuido_para, data_encaminhamento,
                                 criado_em, atualizado_em, numero_vd)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               RETURNING id""",
                            (cpf_rf, nome_rf, logradouro, numero, complemento, bairro,
                             referencia, zona, motivo, status_inicial, session['usuario_id'],
                             responsavel_id, observacoes, anexo_url, anexo_nome,
                             telefone1, telefone2, tipo_competencia, motivo_encaminhamento,
                             atribuido_para, data_encaminhamento,
                             agora, agora, numero_vd)
                        )
                        novo_id = cur.fetchone()['id']
                    except Exception as ex_ins_pg:
                        app.logger.warning(f"[NOVA_VISITA] Fallback de colunas: {ex_ins_pg}")
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        for c_sql in [
                            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS tipo_competencia TEXT DEFAULT 'cadastral'",
                            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS motivo_encaminhamento TEXT",
                            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS parecer_social TEXT",
                            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS atribuido_para INTEGER",
                            "ALTER TABLE solicitacoes_visita ADD COLUMN IF NOT EXISTS data_encaminhamento TEXT",
                        ]:
                            try:
                                cur_f = conn.cursor()
                                cur_f.execute(c_sql)
                                conn.commit()
                            except Exception:
                                pass
                        cur = _exec(conn,
                            """INSERT INTO solicitacoes_visita
                                (cpf_rf, nome_rf, logradouro, numero, complemento, bairro,
                                 referencia, zona, motivo, status, solicitante_id,
                                 responsavel_id, observacoes, anexo_url, anexo_nome,
                                 telefone1, telefone2, tipo_competencia, motivo_encaminhamento,
                                 atribuido_para, data_encaminhamento,
                                 criado_em, atualizado_em, numero_vd)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               RETURNING id""",
                            (cpf_rf, nome_rf, logradouro, numero, complemento, bairro,
                             referencia, zona, motivo, status_inicial, session['usuario_id'],
                             responsavel_id, observacoes, anexo_url, anexo_nome,
                             telefone1, telefone2, tipo_competencia, motivo_encaminhamento,
                             atribuido_para, data_encaminhamento,
                             agora, agora, numero_vd)
                        )
                        novo_id = cur.fetchone()['id']
                else:
                    _exec(conn,
                        """INSERT INTO solicitacoes_visita
                            (cpf_rf, nome_rf, logradouro, numero, complemento, bairro,
                             referencia, zona, motivo, status, solicitante_id,
                             responsavel_id, observacoes, anexo_url, anexo_nome,
                             telefone1, telefone2, tipo_competencia, motivo_encaminhamento,
                             atribuido_para, data_encaminhamento,
                             criado_em, atualizado_em, numero_vd)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (cpf_rf, nome_rf, logradouro, numero, complemento, bairro,
                         referencia, zona, motivo, status_inicial, session['usuario_id'],
                         responsavel_id, observacoes, anexo_url, anexo_nome,
                         telefone1, telefone2, tipo_competencia, motivo_encaminhamento,
                         atribuido_para, data_encaminhamento,
                         agora, agora, numero_vd)
                    )
                    novo_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

                # Notifica a Assistente Social atribuída (ou equipe de Assistentes Sociais)
                if atribuir_as or (responsavel_id and any(str(a['id']) == str(responsavel_id) for a in assistentes_sociais)):
                    alvos_as = [as_id_escolhida] if (atribuir_as and as_id_escolhida) else ([responsavel_id] if responsavel_id else [a['id'] for a in assistentes_sociais])
                    for target_as in alvos_as:
                        if target_as and str(target_as) != str(session.get('usuario_id')):
                            _criar_notificacao(
                                conn,
                                usuario_id=int(target_as),
                                titulo=f"Nova Visita Técnica Atribuída ({numero_vd})",
                                mensagem=f"O entrevistador {session.get('usuario_nome', 'Entrevistador')} encaminhou a visita técnica de {nome_rf} ({bairro}) para você. Motivo: {motivo_encaminhamento or 'Avaliação Social'}.",
                                link=url_for('detalhe_visita', visita_id=novo_id),
                                tipo="visita_atribuida"
                            )

            except ValueError as e:
                if str(e) == 'limite_anual':
                    conn.close()
                    flash('Limite de solicitações para o ano atingido. Contate o administrador.', 'erro')
                    return render_template('nova_visita.html', erros=[], form=form, usuarios=usuarios, assistentes_sociais=assistentes_sociais)
                conn.rollback()
                conn.close()
                flash('Erro ao gerar número da solicitação. Tente novamente.', 'erro')
                return render_template('nova_visita.html', erros=[], form=form, usuarios=usuarios, assistentes_sociais=assistentes_sociais)
            except Exception as e_ins:
                app.logger.error(f"[NOVA_VISITA] Erro ao inserir solicitacao: {e_ins}", exc_info=True)
                conn.rollback()
                conn.close()
                flash('Erro ao gerar número da solicitação. Tente novamente.', 'erro')
                return render_template('nova_visita.html', erros=[], form=form, usuarios=usuarios, assistentes_sociais=assistentes_sociais)

            conn.commit()
            conn.close()
            audit('VISITA_CRIADA', f"cpf={cpf_rf} nome={nome_rf} id={novo_id}")
            flash('Solicitação de visita registrada com sucesso!', 'ok')
            return redirect(url_for('detalhe_visita', visita_id=novo_id, imprimir=1))

        conn.close()
        return render_template('nova_visita.html', erros=erros, form=form, usuarios=usuarios, assistentes_sociais=assistentes_sociais)

    # GET — pré-preencher nome_rf a partir do CPF se fornecido na query string
    cpf_qs = request.args.get('cpf', '').strip()
    if cpf_qs:
        atendimento_recente = _fetchone(conn,
            "SELECT nome_rf FROM atendimentos WHERE cpf=? ORDER BY criado_em DESC LIMIT 1",
            (cpf_qs,)
        )
        form['cpf_rf'] = cpf_qs
        if atendimento_recente:
            form['nome_rf'] = atendimento_recente['nome_rf']

    conn.close()
    return render_template('nova_visita.html', erros=erros, form=form, usuarios=usuarios, assistentes_sociais=assistentes_sociais)


@app.route('/visitas/<int:visita_id>/status', methods=['POST'])
def atualizar_status_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    uid = session['usuario_id']
    perfil = session.get('perfil')

    STATUSES_VALIDOS = {'Pendente', 'Em Andamento', 'Realizada', 'Cancelada', 'Não Localizada'}
    STATUS_TERMINAIS = {'Realizada', 'Cancelada', 'Não Localizada'}

    visita = _fetchone(conn, "SELECT * FROM solicitacoes_visita WHERE id=?", (visita_id,))
    if not visita:
        conn.close()
        flash('Solicitação não encontrada.', 'erro')
        return redirect(url_for('painel_visitas'))

    if perfil not in ('admin', 'assistente_social'):
        if visita['solicitante_id'] != uid and visita['responsavel_id'] != uid:
            conn.close()
            flash('Acesso negado.', 'erro')
            return redirect(url_for('painel_visitas'))

    status_anterior = visita['status']

    if status_anterior in STATUS_TERMINAIS:
        conn.close()
        flash('Esta solicitação já foi finalizada e não pode ter o status alterado.', 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    novo_status = request.form.get('novo_status', '').strip()

    if novo_status not in ('Cancelada', 'Não Localizada'):
        conn.close()
        flash('Selecione uma opção válida: Família Não Localizada ou Cancelar Solicitação.', 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    motivo_cancelamento = request.form.get('motivo_cancelamento', '').strip() or None

    if not motivo_cancelamento:
        conn.close()
        flash('Por favor, informe a justificativa / motivo.', 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    agora = datetime.now(_TZ_BELEM).isoformat()

    _exec(conn,
        """UPDATE solicitacoes_visita
           SET status=?, motivo_cancelamento=?, atualizado_em=?
           WHERE id=?""",
        (novo_status, motivo_cancelamento, agora, visita_id)
    )
    conn.commit()
    conn.close()

    audit('VISITA_STATUS_ATUALIZADO', f"id={visita_id} status={status_anterior}→{novo_status}")
    if novo_status == 'Não Localizada':
        flash('Solicitação registrada como Família Não Localizada com sucesso!', 'ok')
    else:
        flash('Solicitação de visita cancelada com sucesso!', 'ok')
    return redirect(url_for('detalhe_visita', visita_id=visita_id))


@app.route('/visitas/<int:visita_id>/excluir', methods=['POST'])
def excluir_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    if session.get('perfil') != 'admin':
        return redirect(url_for('painel_visitas'))

    conn = get_db()
    visita = _fetchone(conn, "SELECT * FROM solicitacoes_visita WHERE id=?", (visita_id,))
    if visita:
        _exec(conn, "DELETE FROM solicitacoes_visita WHERE id=?", (visita_id,))
        conn.commit()
        conn.close()
        audit('VISITA_EXCLUIDA', f"id={visita_id} cpf={visita['cpf_rf']}")
        flash('Solicitação excluída com sucesso.', 'ok')
    else:
        conn.close()
        flash('Solicitação não encontrada.', 'erro')

    return redirect(url_for('painel_visitas'))


# ---------------------------------------------------------------------------
# PDF da solicitação de visita
# ---------------------------------------------------------------------------

@app.route('/visitas/<int:visita_id>/pdf', methods=['GET'])
def pdf_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    visita = _fetchone(conn, "SELECT * FROM solicitacoes_visita WHERE id=?", (visita_id,))
    if not visita:
        conn.close()
        abort(404)
    perfil = session.get('perfil')
    uid = session.get('usuario_id')
    if perfil not in ('admin', 'coordenador', 'assistente_social'):
        if visita.get('solicitante_id') != uid and visita.get('responsavel_id') != uid:
            conn.close()
            audit('ACESSO_NEGADO_PDF_VISITA', f"visita_id={visita_id} usuario_id={uid}")
            flash('Acesso restrito: você só pode exportar PDF de solicitações de visita vinculadas ao seu usuário.', 'erro')
            return redirect(url_for('painel_visitas'))
    conn.close()

    pdf_bytes, numero_vd = gerar_pdf_visita(visita_id)
    if pdf_bytes is None:
        abort(404)
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f"{numero_vd}.pdf",
    )


@app.route('/visitas/resumo/pdf', methods=['GET'])
def pdf_resumo_visitas():
    """Gera o relatório resumo em PDF das visitas solicitadas, em atraso, realizadas ou geral."""
    if _requer_login():
        return redirect(url_for('login'))

    conn = get_db()
    uid = session['usuario_id']
    perfil = session.get('perfil')

    # Parâmetros de filtro
    tipo_resumo   = request.args.get('tipo', '').strip().lower()
    status_filtro = request.args.get('status', '').strip()
    data_ini      = request.args.get('data_ini', '').strip()
    data_fim      = request.args.get('data_fim', '').strip()
    busca         = request.args.get('busca', '').strip()
    zona_filtro   = request.args.get('zona', '').strip()
    bairro_filtro = request.args.get('bairro', '').strip()

    # Mapeamento do tipo de resumo para status padrão caso não venha status_filtro
    if tipo_resumo in ('solicitadas', 'pendente', 'pendentes') and not status_filtro:
        status_filtro = 'Pendente'
    elif tipo_resumo in ('atrasadas', 'atrasada', 'atraso') and not status_filtro:
        status_filtro = 'Atrasada'
    elif tipo_resumo in ('realizadas', 'realizada') and not status_filtro:
        status_filtro = 'Realizada'
    elif tipo_resumo in ('em_andamento', 'andamento') and not status_filtro:
        status_filtro = 'Em Andamento'
    elif tipo_resumo in ('canceladas', 'cancelada') and not status_filtro:
        status_filtro = 'Cancelada'

    # Filtro de acesso por perfil
    if perfil in ('admin', 'assistente_social'):
        filtro_acesso = ""
        params_acesso = []
    else:
        filtro_acesso = f"AND (sv.solicitante_id = {PH} OR sv.responsavel_id = {PH})"
        params_acesso = [uid, uid]

    # Contadores gerais para o resumo
    where_acesso = f"WHERE 1=1 {filtro_acesso}"
    todas_visitas = _fetchall(conn,
        f"""SELECT sv.id, sv.status, sv.motivo, sv.criado_em FROM solicitacoes_visita sv {where_acesso}""",
        params_acesso
    )
    cfg = get_config()
    todas_proc, total_atrasadas_geral = _processar_sla_visitas(todas_visitas, cfg)
    
    totais = {
        'Pendente': sum(1 for v in todas_proc if v.get('status') == 'Pendente'),
        'Atrasada': total_atrasadas_geral,
        'Realizada': sum(1 for v in todas_proc if v.get('status') == 'Realizada'),
        'Em Andamento': sum(1 for v in todas_proc if v.get('status') == 'Em Andamento'),
        'Cancelada': sum(1 for v in todas_proc if v.get('status') == 'Cancelada'),
    }

    # Monta filtros para a listagem
    filtro_status = ""
    params_status = []
    if status_filtro and status_filtro != 'Atrasada':
        filtro_status = f"AND sv.status = {PH}"
        params_status = [status_filtro]

    filtro_data = ""
    params_data = []
    if data_ini and data_fim:
        filtro_data = f"AND sv.criado_em BETWEEN {PH} AND {PH}"
        params_data = [data_ini, data_fim + 'T23:59:59']
    elif data_ini:
        filtro_data = f"AND sv.criado_em >= {PH}"
        params_data = [data_ini]
    elif data_fim:
        filtro_data = f"AND sv.criado_em <= {PH}"
        params_data = [data_fim + 'T23:59:59']

    filtro_busca = ""
    params_busca = []
    if busca:
        filtro_busca = f"AND (sv.cpf_rf LIKE {PH} OR LOWER(sv.nome_rf) LIKE LOWER({PH}) OR sv.numero_vd LIKE {PH} OR CAST(sv.id AS TEXT) LIKE {PH})"
        params_busca = [f"%{busca}%", f"%{busca}%", f"%{busca}%", f"%{busca}%"]

    filtro_zona = ""
    params_zona = []
    if zona_filtro:
        filtro_zona = f"AND sv.zona = {PH}"
        params_zona = [zona_filtro]

    filtro_bairro = ""
    params_bairro = []
    if bairro_filtro:
        filtro_bairro = f"AND LOWER(sv.bairro) LIKE LOWER({PH})"
        params_bairro = [f"%{bairro_filtro}%"]

    where = f"WHERE 1=1 {filtro_acesso} {filtro_status} {filtro_data} {filtro_busca} {filtro_zona} {filtro_bairro}"
    params_where = params_acesso + params_status + params_data + params_busca + params_zona + params_bairro

    if status_filtro == 'Atrasada' or tipo_resumo in ('atrasadas', 'atrasada', 'atraso'):
        where_atr = f"WHERE 1=1 {filtro_acesso} AND sv.status = 'Pendente' {filtro_data} {filtro_busca} {filtro_zona} {filtro_bairro}"
        params_atr = params_acesso + params_data + params_busca + params_zona + params_bairro
        visitas_raw = _fetchall(conn,
            f"""SELECT sv.id AS id, sv.cpf_rf, sv.nome_rf, sv.logradouro, sv.numero, sv.complemento, sv.bairro, sv.referencia, sv.zona, sv.motivo, sv.data_realizada, sv.status, sv.solicitante_id, sv.responsavel_id, sv.observacoes, sv.motivo_cancelamento, sv.anexo_url, sv.anexo_nome, sv.atendimento_id, sv.criado_em, sv.atualizado_em, sv.parecer_tecnico_txt, sv.numero_vd, sv.parecer_as_url, sv.parecer_as_nome, sv.telefone1, sv.telefone2,
                       sol.nome AS solicitante_nome,
                       res.nome AS responsavel_nome,
                       res.perfil AS responsavel_perfil
                FROM solicitacoes_visita sv
                JOIN usuarios sol ON sv.solicitante_id = sol.id
                LEFT JOIN usuarios res ON sv.responsavel_id = res.id
                {where_atr}
                ORDER BY sv.criado_em ASC""",
            params_atr
        )
        visitas_proc, _ = _processar_sla_visitas(visitas_raw, cfg)
        visitas = [v for v in visitas_proc if v.get('atrasada')]
    else:
        visitas_raw = _fetchall(conn,
            f"""SELECT sv.id AS id, sv.cpf_rf, sv.nome_rf, sv.logradouro, sv.numero, sv.complemento, sv.bairro, sv.referencia, sv.zona, sv.motivo, sv.data_realizada, sv.status, sv.solicitante_id, sv.responsavel_id, sv.observacoes, sv.motivo_cancelamento, sv.anexo_url, sv.anexo_nome, sv.atendimento_id, sv.criado_em, sv.atualizado_em, sv.parecer_tecnico_txt, sv.numero_vd, sv.parecer_as_url, sv.parecer_as_nome, sv.telefone1, sv.telefone2,
                       sol.nome AS solicitante_nome,
                       res.nome AS responsavel_nome,
                       res.perfil AS responsavel_perfil
                FROM solicitacoes_visita sv
                JOIN usuarios sol ON sv.solicitante_id = sol.id
                LEFT JOIN usuarios res ON sv.responsavel_id = res.id
                {where}
                ORDER BY sv.criado_em DESC""",
            params_where
        )
        visitas, _ = _processar_sla_visitas(visitas_raw, cfg)

    conn.close()

    filtros_dict = {
        'tipo': tipo_resumo,
        'status': status_filtro,
        'data_ini': data_ini,
        'data_fim': data_fim,
        'zona': zona_filtro,
        'bairro': bairro_filtro,
        'busca': busca
    }
    usuario_emissor = {
        'id': uid,
        'nome': session.get('usuario_nome') or session.get('nome') or 'Usuário',
        'perfil': perfil
    }

    pdf_bytes = gerar_pdf_resumo_visitas(visitas, tipo_resumo or status_filtro, filtros_dict, usuario_emissor, cfg, totais)

    tipo_slug = (tipo_resumo or status_filtro or 'geral').lower().replace(' ', '_')
    nome_arquivo = f"resumo-visitas-{tipo_slug}-{datetime.now(_TZ_BELEM).strftime('%Y%m%d-%H%M')}.pdf"

    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype='application/pdf',
        as_attachment=False,
        download_name=nome_arquivo,
    )


# ---------------------------------------------------------------------------
# Registro de resultado da visita
# ---------------------------------------------------------------------------

@app.route('/visitas/<int:visita_id>/resultado', methods=['GET', 'POST'])
def resultado_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    conn   = get_db()
    uid    = session['usuario_id']
    perfil = session.get('perfil')

    visita = _fetchone(conn, "SELECT * FROM solicitacoes_visita WHERE id=?", (visita_id,))
    if not visita:
        conn.close()
        flash('Solicitação não encontrada.', 'erro')
        return redirect(url_for('painel_visitas'))

    STATUS_TERMINAIS = ('Realizada', 'Cancelada')
    if visita['status'] in STATUS_TERMINAIS:
        conn.close()
        flash('Esta solicitação já foi finalizada.', 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    tem_permissao = (perfil in ('admin', 'assistente_social') or
                     visita['solicitante_id'] == uid or
                     visita['responsavel_id'] == uid)
    if not tem_permissao:
        conn.close()
        flash('Acesso negado.', 'erro')
        return redirect(url_for('painel_visitas'))

    erros = []
    hoje  = date.today().isoformat()

    if request.method == 'POST':
        data_realizada = request.form.get('data_realizada', '').strip()
        observacoes    = request.form.get('observacoes', '').strip() or None
        parecer_tecnico_txt = request.form.get('parecer_tecnico_txt', '').strip() or None

        if not data_realizada:
            erros.append('Informe a data de realização da visita.')
        elif data_realizada > hoje:
            erros.append('A data de realização não pode ser uma data futura.')

        if not parecer_tecnico_txt:
            erros.append('Informe o parecer técnico / relatório da visita.')

        if not erros:
            agora = datetime.now(_TZ_BELEM).isoformat()
            cpf_rf  = visita['cpf_rf']
            nome_rf = visita['nome_rf']
            try:
                if _USE_PG:
                    cur = _exec(conn,
                        """INSERT INTO atendimentos
                            (data, cpf, nome_rf, origem, tipos, usuario_id, criado_em)
                           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (data_realizada, cpf_rf, nome_rf,
                         'Visita Domiciliar', 'Visita Domiciliar', uid, agora)
                    )
                    atendimento_id = cur.fetchone()['id']
                else:
                    _exec(conn,
                        """INSERT INTO atendimentos
                            (data, cpf, nome_rf, origem, tipos, usuario_id, criado_em)
                           VALUES (?,?,?,?,?,?,?)""",
                        (data_realizada, cpf_rf, nome_rf,
                         'Visita Domiciliar', 'Visita Domiciliar', uid, agora)
                    )
                    atendimento_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

                _exec(conn,
                    """UPDATE solicitacoes_visita
                       SET status='Realizada', data_realizada=?, observacoes=?,
                           parecer_tecnico_txt=?,
                           atendimento_id=?, atualizado_em=?
                       WHERE id=?""",
                    (data_realizada, observacoes, parecer_tecnico_txt,
                     atendimento_id, agora, visita_id)
                )
                conn.commit()
            except Exception:
                conn.rollback()
                conn.close()
                flash('Erro ao registrar resultado. Tente novamente.', 'erro')
                return redirect(url_for('detalhe_visita', visita_id=visita_id))

            conn.close()
            audit('VISITA_RESULTADO', f"id={visita_id} data={data_realizada}")
            flash('Resultado e relatório registrados com sucesso!', 'ok')
            return redirect(url_for('detalhe_visita', visita_id=visita_id))

    conn.close()
    return render_template('resultado_visita.html',
                           visita=visita, erros=erros, hoje=hoje)


# ---------------------------------------------------------------------------
# Upload de múltiplas fotos da residência
# ---------------------------------------------------------------------------

@app.route('/visitas/<int:visita_id>/fotos', methods=['POST'])
def upload_fotos_visita(visita_id):
    if _requer_login():
        return redirect(url_for('login'))

    conn   = get_db()
    uid    = session['usuario_id']
    perfil = session.get('perfil')

    visita = _fetchone(conn, "SELECT * FROM solicitacoes_visita WHERE id=?", (visita_id,))
    if not visita:
        conn.close()
        flash('Solicitação não encontrada.', 'erro')
        return redirect(url_for('painel_visitas'))

    STATUS_TERMINAIS = ('Realizada', 'Cancelada')
    if visita['status'] in STATUS_TERMINAIS:
        conn.close()
        flash('Não é possível adicionar fotos a uma solicitação finalizada.', 'erro')
        return redirect(url_for('detalhe_visita', visita_id=visita_id))

    tem_permissao = (perfil in ('admin', 'assistente_social') or
                     visita['solicitante_id'] == uid or
                     visita['responsavel_id'] == uid)
    if not tem_permissao:
        conn.close()
        flash('Acesso negado.', 'erro')
        return redirect(url_for('painel_visitas'))

    row_count = _fetchone(conn,
        "SELECT COUNT(*) as n FROM visita_fotos WHERE solicitacao_id=?", (visita_id,))
    fotos_existentes = row_count['n'] if row_count else 0

    arquivos  = request.files.getlist('fotos')
    sucessos  = 0
    erros_msg = []
    agora     = datetime.now().isoformat()

    for arq in arquivos:
        if not arq or not arq.filename:
            continue
        if fotos_existentes + sucessos >= 10:
            erros_msg.append('Limite de 10 fotos por solicitação atingido.')
            break
        err = _validar_foto(arq)
        if err:
            erros_msg.append(err)
            continue
        url_nova, nome_orig = _upload_anexo(arq, pasta='visitas_fotos')
        if url_nova:
            _exec(conn,
                "INSERT INTO visita_fotos (solicitacao_id, url, nome_arquivo, criado_em) VALUES (?,?,?,?)",
                (visita_id, url_nova, nome_orig, agora)
            )
            sucessos += 1
        else:
            erros_msg.append(f"Falha ao enviar '{arq.filename}'.")

    if sucessos > 0:
        conn.commit()
        audit('VISITA_FOTOS', f"id={visita_id} fotos={sucessos}")

    conn.close()

    if sucessos > 0:
        flash(f'{sucessos} foto(s) adicionada(s) com sucesso.', 'ok')
    if erros_msg:
        flash('Erros: ' + ' | '.join(dict.fromkeys(erros_msg)), 'erro')

    return redirect(url_for('detalhe_visita', visita_id=visita_id))


# ---------------------------------------------------------------------------
# Histórico de visitas por família (CPF)
# ---------------------------------------------------------------------------

@app.route('/visitas/familia/<cpf>', methods=['GET'])
def historico_familia(cpf):
    if _requer_login():
        return redirect(url_for('login'))

    cpf_digits = ''.join(c for c in cpf if c.isdigit())
    if not validar_cpf(cpf_digits):
        return render_template('historico_familia.html',
                               visitas=[], cpf=cpf, nome_rf=None,
                               erro='CPF inválido.'), 400

    conn   = get_db()
    uid    = session['usuario_id']
    perfil = session.get('perfil')

    if perfil in ('admin', 'assistente_social'):
        visitas = _fetchall(conn, """
            SELECT sv.id AS id, sv.cpf_rf, sv.nome_rf, sv.logradouro, sv.numero, sv.complemento, sv.bairro, sv.referencia, sv.zona, sv.motivo, sv.data_realizada, sv.status, sv.solicitante_id, sv.responsavel_id, sv.observacoes, sv.motivo_cancelamento, sv.anexo_url, sv.anexo_nome, sv.atendimento_id, sv.criado_em, sv.atualizado_em, sv.parecer_tecnico_txt, sv.numero_vd, sv.parecer_as_url, sv.parecer_as_nome, sv.telefone1, sv.telefone2, u.nome as responsavel_nome, u.perfil as responsavel_perfil
            FROM solicitacoes_visita sv
            LEFT JOIN usuarios u ON u.id = sv.responsavel_id
            WHERE sv.cpf_rf = ?
            ORDER BY sv.criado_em DESC
        """, (cpf_digits,))
    else:
        visitas = _fetchall(conn, """
            SELECT sv.id AS id, sv.cpf_rf, sv.nome_rf, sv.logradouro, sv.numero, sv.complemento, sv.bairro, sv.referencia, sv.zona, sv.motivo, sv.data_realizada, sv.status, sv.solicitante_id, sv.responsavel_id, sv.observacoes, sv.motivo_cancelamento, sv.anexo_url, sv.anexo_nome, sv.atendimento_id, sv.criado_em, sv.atualizado_em, sv.parecer_tecnico_txt, sv.numero_vd, sv.parecer_as_url, sv.parecer_as_nome, sv.telefone1, sv.telefone2, u.nome as responsavel_nome, u.perfil as responsavel_perfil
            FROM solicitacoes_visita sv
            LEFT JOIN usuarios u ON u.id = sv.responsavel_id
            WHERE sv.cpf_rf = ? AND (sv.solicitante_id = ? OR sv.responsavel_id = ?)
            ORDER BY sv.criado_em DESC
        """, (cpf_digits, uid, uid))

    nome_rf = visitas[0]['nome_rf'] if visitas else None
    conn.close()
    return render_template('historico_familia.html',
                           visitas=visitas, cpf=cpf_digits,
                           nome_rf=nome_rf, erro=None)



# ---------------------------------------------------------------------------
# Módulo de Editor de Documentos Oficiais ("Word Interno" A4)
# ---------------------------------------------------------------------------

def _gerar_modelo_documento_html(tipo='visita', nome_rf='', cpf_rf='', nis='', endereco='', numero_seq=1, operador_nome='', setor_nome=''):
    """Gera o modelo HTML oficial de documentos do sistema com o cabeçalho institucional oficial anexado pelo usuário."""
    agora_belem = datetime.now(_TZ_BELEM)
    data_extenso = agora_belem.strftime('%d de %B de %Y').replace('January', 'janeiro').replace('February', 'fevereiro').replace('March', 'março').replace('April', 'abril').replace('May', 'maio').replace('June', 'junho').replace('July', 'julho').replace('August', 'agosto').replace('September', 'setembro').replace('October', 'outubro').replace('November', 'novembro').replace('December', 'dezembro')
    data_curta = agora_belem.strftime('%d/%m/%Y')
    
    cfg = get_config()
    municipio = cfg.get('municipio', 'Tomé-Açu / PA')
    setor = setor_nome or cfg.get('setor_nome', 'Secretaria Municipal de Trabalho e Assistência Social — SETAS')
    operador = operador_nome or 'Servidor Responsável'

    num_vd = f"VD-{agora_belem.year}-{numero_seq:06d}"

    header_img_src = "/static/logos/cabecalho_visita.png"
    path_cab = os.path.join(LOGOS_DIR, 'cabecalho_visita.png')
    if os.path.exists(path_cab):
        try:
            with open(path_cab, 'rb') as f:
                b64_c = base64.b64encode(f.read()).decode('utf-8')
                header_img_src = f"data:image/png;base64,{b64_c}"
        except Exception:
            pass

    header_banner_html = f"""<div style="text-align: center; margin-top: -10px; margin-bottom: 12px; border-bottom: 2px solid #047857; padding-bottom: 6px;">
    <img src="{header_img_src}" alt="Cabeçalho Oficial Prefeitura Municipal de Tomé-Açu - SETAS - Cadastro Único - Bolsa Família" style="width: 100%; max-height: 110px; object-fit: contain;">
</div>"""

    footer_img_src = "/static/logos/rodape_visita.png"
    path_rod = os.path.join(LOGOS_DIR, 'rodape_visita.png')
    if os.path.exists(path_rod):
        try:
            with open(path_rod, 'rb') as f:
                b64_r = base64.b64encode(f.read()).decode('utf-8')
                footer_img_src = f"data:image/png;base64,{b64_r}"
        except Exception:
            pass

    footer_banner_html = f"""<div style="margin-top: 30px; text-align: center; border-top: 1px solid #CBD5E1; padding-top: 8px;">
    <img src="{footer_img_src}" alt="Rodapé Oficial Prefeitura de Tomé-Açu - SETAS - Cadastro Único" style="width: 100%; max-height: 75px; object-fit: contain;">
</div>"""

    if tipo == 'parecer':
        return f"""{header_banner_html}
<div style="text-align: center; margin: 20px 0;">
    <h2 style="font-size: 14pt; font-weight: bold; color: #047857; text-decoration: underline; margin: 0;">
        PARECER TÉCNICO SOCIAL — SERVIÇO SOCIAL
    </h2>
    <span style="font-size: 9.5pt; color: #64748B;">Referência: Solicitação de Visita Domiciliar Nº {{{{numero_vd}}}}</span>
</div>

<div style="background-color: #F8FAFC; border: 1px solid #CBD5E1; border-left: 4px solid #047857; padding: 10px 14px; margin-bottom: 15px;">
    <strong style="color: #047857; font-size: 10pt;">📋 IDENTIFICAÇÃO DO USUÁRIO / FAMÍLIA:</strong>
    <table style="width: 100%; margin-top: 4px; font-size: 10pt; color: #1E293B; border-collapse: collapse;">
        <tr>
            <td style="padding: 2px 0; width: 65%;"><strong>Nome do RF:</strong> {{{{nome_rf}}}}</td>
            <td style="padding: 2px 0;"><strong>CPF:</strong> {{{{cpf_rf}}}}</td>
        </tr>
        <tr>
            <td style="padding: 2px 0;"><strong>Endereço:</strong> {{{{endereco}}}}</td>
            <td style="padding: 2px 0;"><strong>Data Realização:</strong> {{{{data_realizada}}}}</td>
        </tr>
    </table>
</div>

<p style="font-size: 10.5pt; font-weight: bold; color: #047857; margin-top: 15px;">
    1. ANÁLISE SOCIOECONÔMICA E AVALIAÇÃO TÉCNICA:
</p>
<div style="border: 1px solid #CBD5E1; padding: 12px; min-height: 160px; font-size: 10.5pt; line-height: 1.6; background-color: #FFFFFF; border-radius: 4px;">
    {{{{parecer_tecnico_txt}}}}
</div>

<p style="font-size: 10.5pt; font-weight: bold; color: #047857; margin-top: 15px;">
    2. CONCLUSÃO E ENCAMINHAMENTO TÉCNICO:
</p>
<p style="font-size: 10pt; line-height: 1.6; text-align: justify; text-indent: 30px;">
    Com base na avaliação social realizada e nas diretrizes da Política Nacional de Assistência Social (PNAS) e Lei Orgânica de Assistência Social (LOAS), emitimos o parecer favorável ao acompanhamento e atualização cadastral do usuário no Sistema do Cadastro Único.
</p>

<div style="text-align: right; margin-top: 25px; font-size: 10pt; color: #334155;">
    Tomé-Açu/PA, {data_extenso}.
</div>

<div style="margin-top: 45px; text-align: center;">
    <div style="width: 300px; margin: 0 auto; border-top: 1px solid #0F172A; padding-top: 6px;">
        <strong style="font-size: 10.5pt; color: #0F172A; display: block;">{{{{assistente_social_nome}}}}</strong>
        <span style="font-size: 9pt; color: #64748B;">Assistente Social — CRESS Nº _________________</span><br>
        <span style="font-size: 8.5pt; color: #94A3B8;">SETAS — Prefeitura Municipal de Tomé-Açu</span>
    </div>
</div>
{footer_banner_html}"""

    elif tipo == 'relatorio':
        return f"""{header_banner_html}
<div style="text-align: center; margin: 15px 0;">
    <h2 style="font-size: 14pt; font-weight: bold; color: #047857; text-transform: uppercase; margin: 0;">
        RELATÓRIO MENSAL DE ATENDIMENTOS E VISITAS DOMICILIARES
    </h2>
    <span style="font-size: 10pt; font-weight: bold; color: #64748B;">MÊS DE REFERÊNCIA: {{{{mes_ano}}}}</span>
</div>

<div style="display: flex; gap: 10px; margin-bottom: 15px;">
    <div style="flex: 1; border: 1px solid #047857; background: #F0FDF4; padding: 10px; border-radius: 4px; text-align: center;">
        <span style="font-size: 8.5pt; font-weight: bold; color: #047857; text-transform: uppercase;">Total de Atendimentos</span>
        <div style="font-size: 18pt; font-weight: 800; color: #047857;">{{{{total_atendimentos}}}}</div>
    </div>
    <div style="flex: 1; border: 1px solid #783DB2; background: #F3E8FF; padding: 10px; border-radius: 4px; text-align: center;">
        <span style="font-size: 8.5pt; font-weight: bold; color: #783DB2; text-transform: uppercase;">Solicitações de Visita</span>
        <div style="font-size: 18pt; font-weight: 800; color: #783DB2;">{{{{total_visitas}}}}</div>
    </div>
    <div style="flex: 1; border: 1px solid #0284C7; background: #E0F2FE; padding: 10px; border-radius: 4px; text-align: center;">
        <span style="font-size: 8.5pt; font-weight: bold; color: #0284C7; text-transform: uppercase;">Visitas Realizadas</span>
        <div style="font-size: 18pt; font-weight: 800; color: #0284C7;">{{{{visitas_realizadas}}}}</div>
    </div>
</div>

<p style="font-size: 10.5pt; font-weight: bold; color: #047857; margin-top: 15px;">
    1. SÍNTESE EXECUTIVA DO PERÍODO:
</p>
<p style="font-size: 10pt; line-height: 1.6; text-align: justify; text-indent: 30px;">
    Apresentamos o relatório consolidado dos atendimentos prestados à população do município de Tomé-Açu referente ao mês de {{{{mes_ano}}}}, englobando novos cadastramentos, atualizações cadastrais do Cadastro Único e visitas domiciliares acompanhadas.
</p>

<p style="font-size: 10.5pt; font-weight: bold; color: #047857; margin-top: 15px;">
    2. OBSERVAÇÕES E CONSIDERAÇÕES DA GESTÃO:
</p>
<div style="border: 1px solid #CBD5E1; padding: 12px; min-height: 100px; font-size: 10pt; line-height: 1.6; background-color: #FFFFFF; border-radius: 4px;">
    Todas as metas de atendimento presencial e averiguação cadastral foram cumpridas conforme o calendário do Ministério do Desenvolvimento Social.
</div>

<div style="text-align: right; margin-top: 25px; font-size: 10pt; color: #334155;">
    Tomé-Açu/PA, {data_extenso}.
</div>

<div style="margin-top: 40px; text-align: center;">
    <div style="width: 300px; margin: 0 auto; border-top: 1px solid #0F172A; padding-top: 6px;">
        <strong style="font-size: 10.5pt; color: #0F172A; display: block;">{operador}</strong>
        <span style="font-size: 9pt; color: #64748B;">Coordenação do Cadastro Único e Bolsa Família</span><br>
        <span style="font-size: 8.5pt; color: #94A3B8;">Prefeitura Municipal de Tomé-Açu</span>
    </div>
</div>
{footer_banner_html}"""

    elif tipo == 'plano_integridade':
        return f"""{header_banner_html}
<div style="text-align: center; margin: 12px 0 18px 0;">
    <h2 style="font-size: 13.5pt; font-weight: bold; color: #047857; text-transform: uppercase; margin: 0;">
        PLANO MUNICIPAL DE INTEGRIDADE E SEGURANÇA DA INFORMAÇÃO DO CADASTRO ÚNICO
    </h2>
    <span style="font-size: 9.5pt; font-weight: bold; color: #475569;">
        Em conformidade com a Instrução Normativa SAGICAD/MDS nº 18/2026 e Informes nº 85, 88 e 92
    </span>
</div>

<p style="font-size: 10pt; font-weight: bold; color: #047857; margin-top: 12px;">
    1. OBJETIVO E FUNDAMENTAÇÃO NORMATIVA:
</p>
<p style="font-size: 9.5pt; line-height: 1.55; text-align: justify; text-indent: 28px;">
    O presente Plano Municipal de Integridade do Cadastro Único do Município de Tomé-Açu/PA estabelece os fluxos internos de governança, controle de acesso, prevenção a fraudes cibernéticas e monitoramento operacional, nos termos da <strong>Instrução Normativa SAGICAD/MDS nº 18/2026</strong>, da Lei Geral de Proteção de Dados Pessoais (Lei nº 13.709/2018 — LGPD) e das diretrizes dos Informes SAGICAD nº 85, nº 88 e nº 92.
</p>

<p style="font-size: 10pt; font-weight: bold; color: #047857; margin-top: 12px;">
    2. MONITORAMENTO DE OPERAÇÕES E PREVENÇÃO A VOLUMES ATÍPICOS (INFORMES 85 E 88):
</p>
<ul style="font-size: 9.5pt; line-height: 1.55; color: #1E293B; margin-top: 4px;">
    <li><strong>Monitoramento Sistemático de Logs:</strong> A Coordenação Municipal realiza conferência semanal do Painel de Auditoria e Integridade para identificar picos atípicos de consultas, cadastramentos ou atualizações fora do padrão médio humano.</li>
    <li><strong>Controle de Horário de Expediente:</strong> Operações registradas fora do horário regulamentar (07h00 às 19h00, de segunda a sexta-feira) são automaticamente sinalizadas com alerta de auditoria para verificação imediata da gestão.</li>
    <li><strong>Vedação Absoluta a Robôs e Scripts:</strong> É terminantemente proibido o uso de extensões de navegador, scripts automatizados, macros ou softwares de captura de tela/dados (<em>web scraping</em>) nos portais federais do Cadastro Único, SIBEC e CECAD.</li>
</ul>

<p style="font-size: 10pt; font-weight: bold; color: #047857; margin-top: 12px;">
    3. GESTÃO RÍGIDA DE PERFIS, SENHAS E BLOQUEIO CAUTELAR (INFORME Nº 92 / GERID):
</p>
<ul style="font-size: 9.5pt; line-height: 1.55; color: #1E293B; margin-top: 4px;">
    <li><strong>Revisão Mensal de Operadores:</strong> A gestão municipal audita mensalmente a aba "Entrevistadores/Operadores" no Portal Analítico e no sistema GERID/GOV.BR, desativando imediatamente servidores desligados, transferidos ou em afastamento legal.</li>
    <li><strong>Uso Pessoal e Intransferível:</strong> Todos os operadores assinam digitalmente e fisicamente o Termo de Responsabilidade e Confidencialidade, sendo vedado o compartilhamento de credenciais ou sessões simultâneas.</li>
    <li><strong>Bloqueio Preventivo Local:</strong> Diante de qualquer indício de desvio de finalidade ou acesso suspeito, a Coordenação efetua a suspensão cautelar imediata do perfil antes mesmo de diligência federal.</li>
</ul>

<p style="font-size: 10pt; font-weight: bold; color: #047857; margin-top: 12px;">
    4. EXTRAÇÃO MASSIVA EXCLUSIVA POR CANAIS OFICIAIS HOMOLOGADOS:
</p>
<p style="font-size: 9.5pt; line-height: 1.55; text-align: justify; text-indent: 28px;">
    Para fins de planejamento, busca ativa, averiguação e revisão cadastral, a equipe técnica municipal utiliza exclusivamente a exportação institucional em lote (.CSV) via <strong>Portal de Gestão do Cadastro Único (Consultas &gt; Consulta Qualificação)</strong>, <strong>CECAD</strong>, <strong>VIS DATA</strong> e <strong>Folha SIBEC</strong>, preservando a estabilidade da infraestrutura nacional.
</p>

<div style="text-align: right; margin-top: 22px; font-size: 10pt; color: #334155;">
    Tomé-Açu/PA, {data_extenso}.
</div>

<div style="margin-top: 38px; display: flex; justify-content: space-between; text-align: center;">
    <div style="width: 45%; border-top: 1px solid #0F172A; padding-top: 6px;">
        <strong style="font-size: 10pt; color: #0F172A; display: block;">{operador}</strong>
        <span style="font-size: 8.5pt; color: #64748B;">Coordenação Municipal do Cadastro Único</span>
    </div>
    <div style="width: 45%; border-top: 1px solid #0F172A; padding-top: 6px;">
        <strong style="font-size: 10pt; color: #0F172A; display: block;">Secretaria Municipal de Assistência Social</strong>
        <span style="font-size: 8.5pt; color: #64748B;">SETAS — Prefeitura Municipal de Tomé-Açu/PA</span>
    </div>
</div>
{footer_banner_html}"""

    else: # Modelo Solicitação de Visita (default)
        return f"""{header_banner_html}
<div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; background: #F8FAFC; border: 1px solid #CBD5E1; padding: 8px 14px; border-radius: 4px;">
    <strong style="font-size: 12pt; color: #047857;">REQUISIÇÃO DE VISITA DOMICILIAR — VD</strong>
    <span style="font-size: 11pt; font-weight: bold; color: #0F172A;">Nº {{{{numero_vd}}}}</span>
</div>

<div style="border: 1px solid #CBD5E1; padding: 12px; margin-bottom: 15px; background-color: #FFFFFF; border-radius: 4px;">
    <h5 style="margin: 0 0 8px 0; color: #047857; font-size: 10pt; text-transform: uppercase; border-bottom: 1px solid #E2E8F0; padding-bottom: 4px;">
        1. DADOS DA FAMÍLIA / BENEFICIÁRIO
    </h5>
    <table style="width: 100%; font-size: 10pt; color: #1E293B; border-collapse: collapse;">
        <tr>
            <td style="padding: 4px 0; width: 60%;"><strong>Responsável Familiar (RF):</strong> {{{{nome_rf}}}}</td>
            <td style="padding: 4px 0;"><strong>CPF:</strong> {{{{cpf_rf}}}}</td>
        </tr>
        <tr>
            <td style="padding: 4px 0;"><strong>Endereço / Logradouro:</strong> {{{{endereco}}}}</td>
            <td style="padding: 4px 0;"><strong>Bairro/Zona:</strong> {{{{bairro}}}}</td>
        </tr>
        <tr>
            <td style="padding: 4px 0;"><strong>Ponto de Referência:</strong> {{{{referencia}}}}</td>
            <td style="padding: 4px 0;"><strong>Telefones de Contato:</strong> {{{{telefone1}}}} / {{{{telefone2}}}}</td>
        </tr>
    </table>
</div>

<div style="border: 1px solid #CBD5E1; padding: 12px; margin-bottom: 15px; background-color: #FFFFFF; border-radius: 4px;">
    <h5 style="margin: 0 0 8px 0; color: #047857; font-size: 10pt; text-transform: uppercase; border-bottom: 1px solid #E2E8F0; padding-bottom: 4px;">
        2. DADOS DA SOLICITAÇÃO DE VISITA
    </h5>
    <table style="width: 100%; font-size: 10pt; color: #1E293B; border-collapse: collapse;">
        <tr>
            <td style="padding: 4px 0; width: 60%;"><strong>Motivo da Visita:</strong> {{{{motivo}}}}</td>
            <td style="padding: 4px 0;"><strong>Data da Solicitação:</strong> {{{{data_solicitacao}}}}</td>
        </tr>
        <tr>
            <td style="padding: 4px 0;"><strong>Solicitante do Registro:</strong> {{{{solicitante_nome}}}}</td>
            <td style="padding: 4px 0;"><strong>Entrevistador / AS Responsável:</strong> {{{{responsavel_nome}}}}</td>
        </tr>
    </table>
</div>

<div style="border: 1px solid #CBD5E1; border-left: 4px solid #783DB2; padding: 10px 14px; margin-bottom: 20px; background-color: #F8FAFC;">
    <strong style="color: #783DB2; font-size: 9.5pt;">ORIENTAÇÕES INSTITUCIONAIS PARA A VISITA DOMICILIAR:</strong>
    <p style="margin: 4px 0 0 0; font-size: 9pt; color: #475569; line-height: 1.5;">
        O entrevistador/assistente social deve verificar in loco a composição familiar, infraestrutura do domicílio e renda declarada, respeitando os direitos fundamentais do cidadão de acordo com as diretrizes do MDS.
    </p>
</div>

<div style="margin-top: 40px; display: flex; justify-content: space-between; text-align: center;">
    <div style="width: 45%; border-top: 1px solid #0F172A; padding-top: 5px;">
        <strong style="font-size: 9.5pt; color: #0F172A; display: block;">{{{{responsavel_nome}}}}</strong>
        <span style="font-size: 8.5pt; color: #64748B;">Assinatura do Entrevistador / AS</span>
    </div>
    <div style="width: 45%; border-top: 1px solid #0F172A; padding-top: 5px;">
        <strong style="font-size: 9.5pt; color: #0F172A; display: block;">{{{{nome_rf}}}}</strong>
        <span style="font-size: 8.5pt; color: #64748B;">Assinatura do Responsável Familiar (RF)</span>
    </div>
</div>
{footer_banner_html}"""


@app.route('/documentos')
def listar_documentos():
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso restrito à Coordenação e Administrador.', 'erro')
        return redirect(url_for('dashboard'))

    conn = get_db()
    busca = request.args.get('busca', '').strip()
    tipo = request.args.get('tipo', '').strip()

    sql = "SELECT d.id AS id, d.titulo, d.tipo, d.conteudo_html, d.atendimento_id, d.visita_id, d.cpf_rf, d.nome_rf, d.criador_id, d.criado_em, d.atualizado_em, u.nome as criador_nome FROM documentos_editaveis d LEFT JOIN usuarios u ON u.id = d.criador_id WHERE 1=1"
    params = []

    if busca:
        sql += " AND (d.titulo LIKE ? OR d.nome_rf LIKE ? OR d.cpf_rf LIKE ?)"
        params.extend([f"%{busca}%", f"%{busca}%", f"%{busca}%"])

    if tipo:
        sql += " AND d.tipo = ?"
        params.append(tipo)

    sql += " ORDER BY d.atualizado_em DESC"
    documentos = _fetchall(conn, sql, tuple(params))
    conn.close()

    return render_template('lista_documentos.html', documentos=documentos, busca=busca, tipo=tipo)


@app.route('/documentos/novo')
def novo_documento():
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso restrito à Coordenação e Administrador.', 'erro')
        return redirect(url_for('dashboard'))

    modelo_tipo = request.args.get('modelo', 'memorando')
    atendimento_id = request.args.get('atendimento_id', type=int)
    visita_id = request.args.get('visita_id', type=int)
    cpf_rf = request.args.get('cpf', '').strip()

    conn = get_db()
    nome_rf, nis, endereco = '', '', ''

    if atendimento_id:
        at = _fetchone(conn, "SELECT * FROM atendimentos WHERE id=?", (atendimento_id,))
        if at:
            cpf_rf = at['cpf']
            nome_rf = at['nome_rf']
    elif visita_id:
        v = _fetchone(conn, "SELECT * FROM solicitacoes_visita WHERE id=?", (visita_id,))
        if v:
            cpf_rf = v['cpf_rf']
            nome_rf = v['nome_rf']
            endereco = f"{v.get('logradouro','')}, {v.get('numero','')}, {v.get('bairro','')}"

    atendimentos_recentes = _fetchall(conn, "SELECT id, cpf, nome_rf FROM atendimentos ORDER BY id DESC LIMIT 50")
    conn.close()

    operador_nome = session.get('usuario_nome', 'Servidor Responsável')

    conteudo_inicial = _gerar_modelo_documento_html(
        tipo=modelo_tipo,
        nome_rf=nome_rf,
        cpf_rf=cpf_rf,
        nis=nis,
        endereco=endereco,
        numero_seq=1,
        operador_nome=operador_nome
    )

    titulo_padrao = (
        "Plano Municipal de Integridade do Cadastro Único (IN SAGICAD nº 18/2026)"
        if modelo_tipo == 'plano_integridade'
        else f"{modelo_tipo.capitalize()} Oficial - {nome_rf or 'Novo Documento'}"
    )
    doc_fake = {
        'id': None,
        'titulo': titulo_padrao,
        'tipo': modelo_tipo,
        'conteudo_html': conteudo_inicial,
        'atendimento_id': atendimento_id,
        'visita_id': visita_id,
        'cpf_rf': cpf_rf,
        'nome_rf': nome_rf
    }

    return render_template('editor_documentos.html', doc=doc_fake, atendimentos_recentes=atendimentos_recentes)


@app.route('/documentos/<int:doc_id>/editar')
def editar_documento(doc_id):
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso restrito à Coordenação e Administrador.', 'erro')
        return redirect(url_for('dashboard'))

    conn = get_db()
    doc = _fetchone(conn, "SELECT * FROM documentos_editaveis WHERE id=?", (doc_id,))
    atendimentos_recentes = _fetchall(conn, "SELECT id, cpf, nome_rf FROM atendimentos ORDER BY id DESC LIMIT 50")
    conn.close()

    if not doc:
        flash('Documento não encontrado.', 'erro')
        return redirect(url_for('listar_documentos'))

    return render_template('editor_documentos.html', doc=dict(doc), atendimentos_recentes=atendimentos_recentes)


@app.route('/documentos/salvar', methods=['POST'])
def salvar_documento():
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        return jsonify({'sucesso': False, 'erro': 'Acesso restrito à Coordenação e Administrador.'}), 403

    dados = request.get_json() or {}
    doc_id = dados.get('id')
    titulo = dados.get('titulo', 'Documento Sem Título').strip()
    tipo = dados.get('tipo', 'memorando').strip()
    conteudo_html = dados.get('conteudo_html', '').strip()
    atendimento_id = dados.get('atendimento_id')
    visita_id = dados.get('visita_id')
    cpf_rf = dados.get('cpf_rf', '').strip()
    nome_rf = dados.get('nome_rf', '').strip()

    if not titulo:
        titulo = "Documento Sem Título"

    conn = get_db()
    agora_iso = datetime.now(_TZ_BELEM).isoformat()
    uid = session['usuario_id']

    if doc_id:
        _exec(conn, """
            UPDATE documentos_editaveis
            SET titulo=?, tipo=?, conteudo_html=?, atendimento_id=?, visita_id=?, cpf_rf=?, nome_rf=?, atualizado_em=?
            WHERE id=?
        """, (titulo, tipo, conteudo_html, atendimento_id, visita_id, cpf_rf, nome_rf, agora_iso, doc_id))
        conn.commit()
        nuevo_id = doc_id
        audit('DOCUMENTO_EDITADO', f"id={doc_id}, titulo={titulo}")
    else:
        if _is_pg():
            row = _fetchone(conn, """
                INSERT INTO documentos_editaveis (titulo, tipo, conteudo_html, atendimento_id, visita_id, cpf_rf, nome_rf, criador_id, criado_em, atualizado_em)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """, (titulo, tipo, conteudo_html, atendimento_id, visita_id, cpf_rf, nome_rf, uid, agora_iso, agora_iso))
            nuevo_id = row['id']
        else:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO documentos_editaveis (titulo, tipo, conteudo_html, atendimento_id, visita_id, cpf_rf, nome_rf, criador_id, criado_em, atualizado_em)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (titulo, tipo, conteudo_html, atendimento_id, visita_id, cpf_rf, nome_rf, uid, agora_iso, agora_iso))
            nuevo_id = cur.lastrowid
        conn.commit()
        audit('DOCUMENTO_CRIADO', f"id={nuevo_id}, titulo={titulo}")

    conn.close()
    return jsonify({
        'sucesso': True,
        'id': nuevo_id,
        'mensagem': 'Documento salvo com sucesso no banco de dados.'
    })


@app.route('/documentos/<int:doc_id>/excluir', methods=['POST'])
def excluir_documento(doc_id):
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso negado.', 'erro')
        return redirect(url_for('dashboard'))

    conn = get_db()
    doc = _fetchone(conn, "SELECT titulo FROM documentos_editaveis WHERE id=?", (doc_id,))
    if doc:
        _exec(conn, "DELETE FROM documentos_editaveis WHERE id=?", (doc_id,))
        conn.commit()
        audit('DOCUMENTO_EXCLUIDO', f"id={doc_id}, titulo={doc['titulo']}")
        flash('Documento excluído com sucesso.', 'ok')
    else:
        flash('Documento não encontrado.', 'erro')

    conn.close()
    return redirect(url_for('listar_documentos'))


@app.route('/documentos/<int:doc_id>/docx')
def exportar_documento_docx(doc_id):
    """Gera um arquivo real do Microsoft Word (.DOCX) contendo o texto formatado do documento."""
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso restrito à Coordenação e Administrador.', 'erro')
        return redirect(url_for('dashboard'))

    conn = get_db()
    doc = _fetchone(conn, "SELECT * FROM documentos_editaveis WHERE id=?", (doc_id,))
    conn.close()

    if not doc:
        flash('Documento não encontrado.', 'erro')
        return redirect(url_for('listar_documentos'))

    import docx
    from docx.shared import Pt, Inches, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    import re

    document = docx.Document()
    
    for section in document.sections:
        section.top_margin = Inches(1.0)
        section.bottom_margin = Inches(1.0)
        section.left_margin = Inches(1.0)
        section.right_margin = Inches(1.0)

    raw_html = doc['conteudo_html']
    clean_text = re.sub(r'<h[1-6][^>]*>(.*?)</h[1-6]>', r'\n\1\n', raw_html, flags=re.IGNORECASE)
    clean_text = re.sub(r'<p[^>]*>(.*?)</p>', r'\1\n', clean_text, flags=re.IGNORECASE)
    clean_text = re.sub(r'<br\s*/?>', r'\n', clean_text, flags=re.IGNORECASE)
    clean_text = re.sub(r'<tr[^>]*>(.*?)</tr>', r'\1\n', clean_text, flags=re.IGNORECASE)
    clean_text = re.sub(r'<td[^>]*>(.*?)</td>', r' | \1 ', clean_text, flags=re.IGNORECASE)
    clean_text = re.sub(r'<[^>]+>', '', clean_text)
    
    p_title = document.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run_t = p_title.add_run(doc['titulo'])
    run_t.bold = True
    run_t.font.size = Pt(14)
    run_t.font.color.rgb = RGBColor(4, 120, 87)

    document.add_paragraph()

    lines = [line.strip() for line in clean_text.split('\n') if line.strip()]
    for line in lines:
        p = document.add_paragraph()
        run = p.add_run(line)
        run.font.size = Pt(11)
        run.font.name = 'Arial'

    buf = io.BytesIO()
    document.save(buf)
    buf.seek(0)

    audit('EXPORTAR_DOCX', f"doc_id={doc_id} titulo={doc['titulo']}")
    fn_docx = f"{doc['titulo'].replace(' ', '_')}.docx"
    return send_file(buf, mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document', as_attachment=True, download_name=fn_docx)


@app.route('/documentos/<int:doc_id>/pdf')
def exportar_documento_pdf(doc_id):
    if _requer_login() or session.get('perfil') not in ('admin', 'coordenador'):
        flash('Acesso restrito à Coordenação e Administrador.', 'erro')
        return redirect(url_for('dashboard'))

    conn = get_db()
    doc = _fetchone(conn, "SELECT * FROM documentos_editaveis WHERE id=?", (doc_id,))
    conn.close()

    if not doc:
        flash('Documento não encontrado.', 'erro')
        return redirect(url_for('listar_documentos'))

    audit('EXPORTAR_PDF', f"doc_id={doc_id} titulo={doc['titulo']}")
    return render_template('pdf_documento_editavel.html', doc=dict(doc))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    try:
        init_db()
    except Exception as _e:
        app.logger.error(f"Erro ao inicializar DB no startup local: {_e}")
    app.run(host='0.0.0.0', port=5000, debug=False)
else:
    # Executado pelo gunicorn em produção
    try:
        init_db()
    except Exception as _e:
        app.logger.error(f"Erro ao inicializar DB no startup do Gunicorn: {_e}")
