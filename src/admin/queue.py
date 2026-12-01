"""
Processamento assíncrono de documentos via FastAPI BackgroundTasks.
Emite eventos SSE para acompanhamento em tempo real no frontend.
"""
import asyncio
import json
import os
import time
from pathlib import Path
from typing import AsyncGenerator, Dict

import chromadb

from src.admin import db as admin_db
from src.knowledge.embeddings import embed_text
from src.knowledge.spreadsheet import SPREADSHEET_EXTENSIONS, spreadsheet_chunks

# SSE: dict de queues por doc_id
_sse_queues: Dict[str, asyncio.Queue] = {}

CHROMA_HOST = os.getenv("CHROMA_HOST", "localhost")
CHROMA_PORT = int(os.getenv("CHROMA_PORT", "8000"))
CHROMA_COLLECTION = os.getenv("CHROMA_COLLECTION", "dartha_knowledge")
CHROMA_PERSIST_PATH = os.getenv("CHROMA_PERSIST_PATH", "./chroma_data")

# Indexação de imagens ainda não implementada (o modelo multimodal aceita, mas o
# formato de entrada via OpenRouter precisa ser validado antes).
IMAGE_EXTENSIONS = {"png", "jpg", "jpeg"}


def _get_chroma_collection():
    """Tenta o servidor ChromaDB via HTTP (Docker); se indisponível, cai para
    o modo local persistente (mesmo diretório usado em src/knowledge/base.py
    e scripts/ingest_knowledge.py)."""
    try:
        client = chromadb.HttpClient(host=CHROMA_HOST, port=CHROMA_PORT)
        client.heartbeat()
    except Exception:
        client = chromadb.PersistentClient(path=CHROMA_PERSIST_PATH)
    return client.get_or_create_collection(
        name=CHROMA_COLLECTION,
        metadata={"hnsw:space": "cosine"},
    )


def _chunk_text(text: str, chunk_size: int = 1600, overlap: int = 320) -> list[str]:
    """
    Chunking recursivo simples com overlap.
    Tenta quebrar em parágrafos → frases → caracteres.
    chunk_size e overlap em caracteres (~400 e 80 tokens respectivamente).
    """
    if len(text) <= chunk_size:
        return [text] if text.strip() else []

    chunks = []
    separators = ["\n\n", "\n", ". ", " ", ""]

    def split(text: str, sep_idx: int) -> list[str]:
        if sep_idx >= len(separators):
            return [text[i:i + chunk_size] for i in range(0, len(text), chunk_size - overlap)]
        sep = separators[sep_idx]
        parts = text.split(sep) if sep else list(text)
        result = []
        current = ""
        for part in parts:
            candidate = (current + sep + part) if current else part
            if len(candidate) <= chunk_size:
                current = candidate
            else:
                if current:
                    result.append(current)
                    # overlap: carrega o final do chunk anterior
                    overlap_text = current[-overlap:] if len(current) > overlap else current
                    current = overlap_text + (sep if sep else "") + part
                else:
                    result.extend(split(part, sep_idx + 1))
        if current:
            result.append(current)
        return result

    return [c.strip() for c in split(text, 0) if c.strip() and len(c.strip()) > 30]


def _emit(doc_id: str, event: dict) -> None:
    queue = _sse_queues.get(doc_id)
    if queue:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass


def register_sse(doc_id: str) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    _sse_queues[doc_id] = q
    return q


def unregister_sse(doc_id: str) -> None:
    _sse_queues.pop(doc_id, None)


async def sse_generator(doc_id: str) -> AsyncGenerator[str, None]:
    queue = register_sse(doc_id)
    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=30.0)
                yield f"data: {json.dumps(event)}\n\n"
                if event.get("step") in ("done", "error"):
                    break
            except asyncio.TimeoutError:
                yield "data: {\"step\": \"ping\"}\n\n"
    finally:
        unregister_sse(doc_id)


def process_document(doc_id: str, loop: asyncio.AbstractEventLoop = None) -> None:
    """
    BackgroundTask: lê, chunka, embeda e armazena no ChromaDB.
    Emite eventos SSE em cada etapa.
    """
    import threading

    def _run():
        if not os.getenv("OPENROUTER_API_KEY", ""):
            admin_db.update_status(doc_id, "error", error_msg="OPENROUTER_API_KEY não configurada")
            _emit(doc_id, {"step": "error", "message": "OPENROUTER_API_KEY não configurada"})
            return

        from src.knowledge.safety import SafetyError, check_embedding_guard
        try:
            check_embedding_guard()  # não mistura vetores de modelos diferentes na mesma coleção
        except SafetyError as e:
            admin_db.update_status(doc_id, "error", error_msg=str(e))
            _emit(doc_id, {"step": "error", "message": str(e)})
            return

        doc = admin_db.get_document(doc_id)
        if not doc:
            return

        admin_db.update_status(doc_id, "processing")
        _emit(doc_id, {"step": "reading"})

        # Read raw bytes
        try:
            file_bytes = Path(doc.file_path).read_bytes()
        except Exception as e:
            admin_db.update_status(doc_id, "error", error_msg=f"Leitura: {e}")
            _emit(doc_id, {"step": "error", "message": str(e)})
            return

        try:
            collection = _get_chroma_collection()
        except Exception as e:
            admin_db.update_status(doc_id, "error", error_msg=f"Conexão: {e}")
            _emit(doc_id, {"step": "error", "message": str(e)})
            return

        ext = Path(doc.filename).suffix.lstrip(".").lower()
        doc_title = Path(doc.filename).stem.replace("_", " ").replace("-", " ").title()

        if ext in IMAGE_EXTENSIONS:
            msg = "Indexação de imagens ainda não está habilitada (somente texto)."
            admin_db.update_status(doc_id, "error", error_msg=msg)
            _emit(doc_id, {"step": "error", "message": msg})
            return

        _emit(doc_id, {"step": "chunking"})
        chunks = None
        if ext in SPREADSHEET_EXTENSIONS:
            # planilha: trechos por linha (cabeçalho/seção repetidos); layout livre cai no texto
            try:
                chunks = spreadsheet_chunks(file_bytes, doc.filename)
            except Exception as e:
                print(f"[queue] {doc.filename}: chunking de tabela indisponível ({e}); usando texto")

        # Text branch: extract → chunk → embed per chunk
        if not chunks:
            try:
                from src.tools.file_parser import convert_file_to_text
                text = convert_file_to_text(file_bytes, doc.filename)
                if not text or not text.strip():
                    raise ValueError("Arquivo vazio ou não pôde ser lido como texto")
            except Exception as e:
                admin_db.update_status(doc_id, "error", error_msg=f"Leitura: {e}")
                _emit(doc_id, {"step": "error", "message": str(e)})
                return
            chunks = _chunk_text(text)
        if not chunks:
            admin_db.update_status(doc_id, "error", error_msg="Nenhum chunk gerado")
            _emit(doc_id, {"step": "error", "message": "Nenhum chunk gerado"})
            return

        total = len(chunks)
        _emit(doc_id, {"step": "embedding", "done": 0, "total": total})

        chroma_ids = []
        for i, chunk in enumerate(chunks):
            try:
                vector = embed_text(chunk)
                time.sleep(0.5)
                chunk_id = f"{doc.department}_{doc_id}_{i}"
                collection.add(
                    ids=[chunk_id],
                    embeddings=[vector],
                    documents=[chunk],
                    metadatas=[{
                        "department": doc.department,
                        "source_file": doc.filename,
                        "doc_title": doc_title,
                        "chunk_index": i,
                        "file_type": doc.file_type or "",
                    }],
                )
                chroma_ids.append(chunk_id)
                _emit(doc_id, {"step": "embedding", "done": i + 1, "total": total})
            except Exception as e:
                try:
                    if chroma_ids:
                        collection.delete(ids=chroma_ids)
                except Exception as cleanup_err:
                    print(f"[queue] não consegui limpar os trechos parciais de {doc.filename}: {cleanup_err}")
                admin_db.update_status(doc_id, "error", error_msg=f"Chunk {i}: {e}")
                _emit(doc_id, {"step": "error", "message": str(e)})
                return

        admin_db.update_status(
            doc_id,
            "indexed",
            chunk_count=len(chroma_ids),
            chroma_ids=chroma_ids,
        )
        _emit(doc_id, {"step": "done", "chunk_count": len(chroma_ids)})

    def _run_and_finalize():
        try:
            _run()
        finally:
            try:
                _finish_replacement(doc_id)
            except Exception as e:  # nunca deixa a troca pela metade sem aviso
                print(f"[queue] erro ao concluir a troca de {doc_id}: {e}")

    thread = threading.Thread(target=_run_and_finalize, daemon=True)
    thread.start()


def _finish_replacement(doc_id: str) -> None:
    """
    Uploads com `replace` entram como documento novo (arquivo em .staging) e só trocam o antigo se a indexação der certo.
    Sucesso: backup do antigo, arquivo novo no lugar, vetores e registro antigos removidos.
    Falha: o documento antigo continua intacto e o arquivo temporário é descartado.
    """
    import os as _os
    new = admin_db.get_document(doc_id)
    if not new or not new.replaces_id:
        return
    staged = Path(new.file_path)
    if new.status != "indexed":
        staged.unlink(missing_ok=True)
        admin_db.set_replaces(new.id, None)
        return
    old = admin_db.get_document(new.replaces_id)
    from src.knowledge import safety
    if old is not None and old.status == "indexed":
        try:
            safety.create_backup(f"versão anterior de {old.filename} (substituída)", auto=True, docs=[old])
        except Exception as e:
            print(f"[queue] backup da versão anterior falhou ({e}); seguindo mesmo assim")
    final = Path(old.file_path) if old is not None else staged.parent.parent / new.filename
    final.parent.mkdir(parents=True, exist_ok=True)
    _os.replace(staged, final)
    admin_db.set_file_path(new.id, str(final))
    if old is not None:
        ids = old.chroma_ids_list()
        if ids:
            try:
                _get_chroma_collection().delete(ids=ids)
            except Exception as e:
                print(f"[queue] aviso ao remover os vetores antigos: {e}")
        admin_db.delete_document(old.id)
    admin_db.set_replaces(new.id, None)
