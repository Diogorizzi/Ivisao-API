"""
Proteção da base de documentos (banco vetorial + arquivos).

- Backup por setor ou por documento: vetores (com embeddings), registros do banco e os arquivos originais.
- Restauração sem janela de perda: os vetores do backup entram primeiro, o que sobra é removido depois.
- Verificação de integridade: vetores órfãos, documentos sem vetores, indexações presas, duplicados.
- Trava do modelo de embeddings: impede misturar vetores de modelos diferentes na mesma coleção.
- Teste de busca: o que o agente encontraria para uma pergunta, sem passar pelo modelo de chat.
"""
import gzip
import json
import os
import secrets
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.admin import db as admin_db
from src.admin.db import KnowledgeDocument, _conn
from src.agents import store as agent_store  # tabela admin_audit
from src.knowledge.embeddings import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL, embed_text

BACKUP_ROOT = Path(os.getenv("BASE_BACKUP_DIR", "backups/base"))
AUTO_KEEP = 10  # backups automáticos mais recentes que ficam guardados; os manuais nunca são apagados sozinhos
STUCK_MINUTES = 20
BATCH = 200
_lock = threading.RLock()


class SafetyError(Exception):
    """Erro com mensagem pronta para o administrador."""


def _col():
    from src.admin.queue import _get_chroma_collection
    return _get_chroma_collection()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dept_maps():
    depts = admin_db.get_all_departments()
    return ({d.slug: d.display_name for d in depts}, {d.display_name: d.slug for d in depts})


# ---------------------------------------------------------------------------
# Trava do modelo de embeddings
# ---------------------------------------------------------------------------
def ensure_embedding_guard() -> None:
    with _conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS base_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if conn.execute("SELECT 1 FROM base_meta WHERE key = 'embedding_model'").fetchone() is None:
            conn.execute("INSERT INTO base_meta (key, value) VALUES ('embedding_model', ?)", (EMBEDDING_MODEL,))
            conn.execute("INSERT INTO base_meta (key, value) VALUES ('embedding_dims', ?)", (str(EMBEDDING_DIMENSIONS),))


def check_embedding_guard() -> None:
    """Levanta SafetyError se o modelo atual não é o que gerou os vetores já guardados."""
    ensure_embedding_guard()
    with _conn() as conn:
        m = conn.execute("SELECT value FROM base_meta WHERE key = 'embedding_model'").fetchone()[0]
        d = int(conn.execute("SELECT value FROM base_meta WHERE key = 'embedding_dims'").fetchone()[0])
    if m != EMBEDDING_MODEL or d != EMBEDDING_DIMENSIONS:
        raise SafetyError(
            f"O modelo de embeddings mudou (base: {m}/{d}; agora: {EMBEDDING_MODEL}/{EMBEDDING_DIMENSIONS}). "
            "Misturar modelos estraga a busca. Reindexe todos os setores antes de trocar o modelo.")


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------
def _chunks_of(ids: List[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    col = _col()
    for i in range(0, len(ids), BATCH):
        part = ids[i:i + BATCH]
        got = col.get(ids=part, include=["documents", "metadatas", "embeddings"])
        embs = got["embeddings"] if got.get("embeddings") is not None else []
        for j, cid in enumerate(got["ids"]):
            out.append({"id": cid, "document": got["documents"][j], "metadata": got["metadatas"][j],
                        "embedding": [float(x) for x in embs[j]]})
    return out


def _doc_row(d: KnowledgeDocument) -> Dict[str, Any]:
    return {k: getattr(d, k) for k in ("id", "department", "filename", "file_path", "file_size", "file_type", "status",
                                       "error_msg", "chunk_count", "chroma_ids", "uploaded_at", "indexed_at")}


def create_backup(reason: str, auto: bool, slugs: Optional[List[str]] = None,
                  docs: Optional[List[KnowledgeDocument]] = None) -> str:
    """Backup de setores inteiros (`slugs`, ou todos se vazio) ou de documentos soltos (`docs`)."""
    by_slug, by_display = _dept_maps()
    scope = "docs" if docs is not None else "sector"
    if docs is None:
        slugs = slugs or list(by_slug)
        docs = [d for s in slugs for d in admin_db.get_documents_by_department(by_slug[s])]
    bid = _now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
    root = BACKUP_ROOT / bid
    with _lock:
        (root).mkdir(parents=True, exist_ok=True)
        per: Dict[str, List[KnowledgeDocument]] = {}
        for d in docs:
            per.setdefault(by_display.get(d.department, d.department), []).append(d)
        sectors = []
        for slug, dl in per.items():
            sdir = root / slug
            (sdir / "files").mkdir(parents=True, exist_ok=True)
            ids = [cid for d in dl for cid in d.chroma_ids_list()]
            chunks = _chunks_of(ids)
            with gzip.open(sdir / "chunks.json.gz", "wt", encoding="utf-8") as f:
                json.dump(chunks, f, ensure_ascii=False)
            (sdir / "documents.json").write_text(json.dumps([_doc_row(d) for d in dl], ensure_ascii=False), encoding="utf-8")
            for d in dl:
                src = Path(d.file_path)
                if src.is_file():
                    shutil.copy2(src, sdir / "files" / f"{d.id}__{d.filename}")
            sectors.append({"slug": slug, "display_name": by_slug.get(slug, slug), "docs": len(dl), "chunks": len(chunks)})
        size = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
        manifest = {"id": bid, "created_at": _now().strftime("%Y-%m-%d %H:%M:%S"), "reason": reason, "auto": auto,
                    "scope": scope, "embedding": {"model": EMBEDDING_MODEL, "dims": EMBEDDING_DIMENSIONS},
                    "sectors": sectors, "docs": [{"id": d.id, "filename": d.filename} for d in docs],
                    "size_bytes": size}
        (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        if auto:
            _prune_auto()
    agent_store.audit("base.backup", bid, f"{'auto' if auto else 'manual'} · {reason} · {len(docs)} doc(s)")
    return bid


def _prune_auto() -> None:
    autos = [m for m in list_backups() if m["auto"]]
    for m in autos[AUTO_KEEP:]:
        shutil.rmtree(BACKUP_ROOT / m["id"], ignore_errors=True)


def list_backups() -> List[Dict[str, Any]]:
    out = []
    if BACKUP_ROOT.is_dir():
        for p in BACKUP_ROOT.iterdir():
            mf = p / "manifest.json"
            if mf.is_file():
                try:
                    out.append(json.loads(mf.read_text(encoding="utf-8")))
                except ValueError:
                    pass
    return sorted(out, key=lambda m: m["id"], reverse=True)


def get_backup(bid: str) -> Dict[str, Any]:
    mf = BACKUP_ROOT / bid / "manifest.json"
    if "/" in bid or "\\" in bid or ".." in bid or not mf.is_file():
        raise SafetyError("Backup não encontrado.")
    return json.loads(mf.read_text(encoding="utf-8"))


def delete_backup(bid: str) -> None:
    get_backup(bid)
    shutil.rmtree(BACKUP_ROOT / bid, ignore_errors=True)
    agent_store.audit("base.backup_excluir", bid)


# ---------------------------------------------------------------------------
# Restauração
# ---------------------------------------------------------------------------
def _insert_row(conn, row: Dict[str, Any], display: str) -> None:
    cols = ["id", "department", "filename", "file_path", "file_size", "file_type", "status", "error_msg",
            "chunk_count", "chroma_ids", "uploaded_at", "indexed_at"]
    vals = [row.get(c) for c in cols]
    vals[1] = display
    conn.execute(f"INSERT INTO knowledge_documents ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)


def restore(bid: str, slug: Optional[str] = None) -> Dict[str, Any]:
    """
    Backup de setor: o setor passa a ter exatamente o conteúdo do backup (antes, um backup automático do estado atual).
    Backup de documentos: os documentos voltam, sem mexer nos outros do setor.
    """
    m = get_backup(bid)
    if m["embedding"]["model"] != EMBEDDING_MODEL or m["embedding"]["dims"] != EMBEDDING_DIMENSIONS:
        raise SafetyError("Este backup foi feito com outro modelo de embeddings e não pode ser restaurado sobre a base atual.")
    by_slug, _ = _dept_maps()
    targets = [s for s in m["sectors"] if (slug is None or s["slug"] == slug)]
    if not targets:
        raise SafetyError("O backup não tem esse setor.")
    summary = {"sectors": 0, "docs": 0, "chunks": 0}
    for s in targets:
        sl = s["slug"]
        if sl not in by_slug:
            raise SafetyError(f"O setor “{s['display_name']}” não existe mais. Crie o setor de novo antes de restaurar.")
        display = by_slug[sl]
        sdir = BACKUP_ROOT / bid / sl
        rows = json.loads((sdir / "documents.json").read_text(encoding="utf-8"))
        with gzip.open(sdir / "chunks.json.gz", "rt", encoding="utf-8") as f:
            chunks = json.load(f)
        replace_all = m["scope"] == "sector"

        with _lock:
            current = admin_db.get_documents_by_department(display)
            if replace_all:
                create_backup(f"antes de restaurar {bid} ({display})", auto=True, slugs=[sl])
            else:
                clash = [r["filename"] for r in rows for c in current
                         if c.filename == r["filename"] and c.id != r["id"]]
                if clash:
                    raise SafetyError("Já existe documento com o mesmo nome no setor: " + ", ".join(clash[:3])
                                      + ". Apague-o antes de restaurar este backup.")
            col = _col()
            # 1) os vetores do backup entram primeiro (upsert): se algo falhar aqui, nada foi perdido
            for i in range(0, len(chunks), BATCH):
                part = chunks[i:i + BATCH]
                col.upsert(ids=[c["id"] for c in part], embeddings=[c["embedding"] for c in part],
                           documents=[c["document"] for c in part],
                           metadatas=[{**c["metadata"], "department": display} for c in part])
            keep_ids = {c["id"] for c in chunks}
            # 2) registros e arquivos
            with _conn() as conn:
                if replace_all:
                    stale_ids = [cid for d in current for cid in d.chroma_ids_list() if cid not in keep_ids]
                    conn.execute("DELETE FROM knowledge_documents WHERE department = ?", (display,))
                else:
                    stale_ids = []
                    for r in rows:
                        conn.execute("DELETE FROM knowledge_documents WHERE id = ?", (r["id"],))
                for r in rows:
                    _insert_row(conn, r, display)
            restored_paths = set()
            for r in rows:
                src = sdir / "files" / f"{r['id']}__{r['filename']}"
                dst = Path(r["file_path"])
                if src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                restored_paths.add(str(dst))
            # 3) só agora sai o que não pertence ao backup
            if stale_ids:
                for i in range(0, len(stale_ids), BATCH):
                    col.delete(ids=stale_ids[i:i + BATCH])
            if replace_all:
                for c in current:
                    if c.file_path not in restored_paths:
                        Path(c.file_path).unlink(missing_ok=True)
        summary["sectors"] += 1
        summary["docs"] += len(rows)
        summary["chunks"] += len(chunks)
    agent_store.audit("base.restaurar", bid, f"{summary['docs']} doc(s), {summary['chunks']} trechos" + (f" · {slug}" if slug else ""))
    return summary


# ---------------------------------------------------------------------------
# Integridade
# ---------------------------------------------------------------------------
def integrity_report() -> Dict[str, Any]:
    docs = admin_db.get_all_documents()
    by_slug, by_display = _dept_maps()
    col = _col()
    all_ids = set(col.get(include=[])["ids"])
    referenced: Dict[str, KnowledgeDocument] = {}
    for d in docs:
        for cid in d.chroma_ids_list():
            referenced[cid] = d
    issues: List[Dict[str, Any]] = []
    orphans = sorted(all_ids - set(referenced))
    if orphans:
        issues.append({"kind": "orphans", "severity": "aviso", "fixable": True,
                       "title": f"{len(orphans)} trecho(s) sem documento dono",
                       "detail": "Sobraram de uploads interrompidos ou apagados. Não atrapalham o banco, mas ocupam espaço e podem aparecer nas buscas.",
                       "ids": orphans})
    limit = _now() - timedelta(minutes=STUCK_MINUTES)
    for d in docs:
        sec = by_display.get(d.department, d.department)
        ids = d.chroma_ids_list()
        if d.status in ("pending", "processing"):
            try:
                up = datetime.strptime(d.uploaded_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                up = None
            if up and up < limit:
                issues.append({"kind": "stuck", "severity": "erro", "fixable": True, "doc_id": d.id, "sector": sec,
                               "title": f"{d.filename} está “{d.status}” há mais de {STUCK_MINUTES} minutos",
                               "detail": "A indexação foi interrompida (por exemplo, o servidor reiniciou)."})
        if d.status == "indexed" and d.replaces_id:
            try:
                done_at = datetime.fromisoformat(d.indexed_at) if d.indexed_at else None
            except ValueError:
                done_at = None
            if done_at and done_at < _now() - timedelta(minutes=5):
                issues.append({"kind": "half_swap", "severity": "aviso", "fixable": True, "doc_id": d.id, "sector": sec,
                               "title": f"{d.filename}: a troca de versão ficou pela metade",
                               "detail": "A versão nova está indexada, mas a antiga ainda não foi retirada. Concluir a troca resolve."})
        if d.status == "indexed":
            missing = [i for i in ids if i not in all_ids]
            if missing:
                issues.append({"kind": "missing", "severity": "erro", "fixable": False, "doc_id": d.id, "sector": sec,
                               "title": f"{d.filename} perdeu {len(missing)} de {len(ids)} trechos na base vetorial",
                               "detail": "O agente não encontra o conteúdo completo. Reindexe o documento."})
            elif (d.chunk_count or 0) != len(ids):
                issues.append({"kind": "count", "severity": "aviso", "fixable": False, "doc_id": d.id, "sector": sec,
                               "title": f"{d.filename}: contagem de trechos não bate ({d.chunk_count} no cadastro, {len(ids)} reais)",
                               "detail": ""})
            if not Path(d.file_path).is_file():
                issues.append({"kind": "nofile", "severity": "aviso", "fixable": False, "doc_id": d.id, "sector": sec,
                               "title": f"{d.filename}: arquivo original não está no disco",
                               "detail": "A busca funciona, mas não dá para reindexar nem fazer backup do arquivo."})
    seen: Dict[tuple, int] = {}
    for d in docs:
        if not d.replaces_id:
            seen[(d.department, d.filename)] = seen.get((d.department, d.filename), 0) + 1
    for (dep, fn), n in seen.items():
        if n > 1:
            issues.append({"kind": "dup", "severity": "aviso", "fixable": False, "sector": by_display.get(dep, dep),
                           "title": f"{fn} aparece {n} vezes em {dep}", "detail": "Apague as cópias que sobram."})
    # dimensão dos vetores
    sample = col.get(limit=1, include=["embeddings"])
    if sample["ids"] and len(sample["embeddings"][0]) != EMBEDDING_DIMENSIONS:
        issues.append({"kind": "dims", "severity": "erro", "fixable": False,
                       "title": f"Vetores com {len(sample['embeddings'][0])} dimensões; o modelo atual usa {EMBEDDING_DIMENSIONS}",
                       "detail": "A busca não funciona. Reindexe todos os setores."})
    per = {}
    for d in docs:
        sec = by_display.get(d.department, d.department)
        p = per.setdefault(sec, {"docs": 0, "chunks": 0})
        p["docs"] += 1
        p["chunks"] += len(d.chroma_ids_list())
    return {"at": _now().strftime("%Y-%m-%d %H:%M:%S"), "docs": len(docs), "vectors": len(all_ids),
            "referenced": len(referenced), "issues": issues, "per_sector": per,
            "embedding": {"model": EMBEDDING_MODEL, "dims": EMBEDDING_DIMENSIONS}}


def fix_safe(kinds: List[str]) -> Dict[str, int]:
    """Correções que não perdem informação útil. Os trechos órfãos vão para um backup antes de sair."""
    rep = integrity_report()
    done = {"orphans": 0, "stuck": 0, "half_swap": 0}
    for it in rep["issues"]:
        if it["kind"] == "half_swap" and "half_swap" in kinds:
            from src.admin.queue import _finish_replacement
            _finish_replacement(it["doc_id"])
            done["half_swap"] += 1
        if it["kind"] == "orphans" and "orphans" in kinds:
            ids = it["ids"]
            bid = _now().strftime("%Y%m%d-%H%M%S") + "-orfaos"
            root = BACKUP_ROOT / bid
            with _lock:
                root.mkdir(parents=True, exist_ok=True)
                with gzip.open(root / "orfaos.json.gz", "wt", encoding="utf-8") as f:
                    json.dump(_chunks_of(ids), f, ensure_ascii=False)
                (root / "manifest.json").write_text(json.dumps({
                    "id": bid, "created_at": _now().strftime("%Y-%m-%d %H:%M:%S"), "reason": "trechos órfãos removidos",
                    "auto": True, "scope": "orphans", "embedding": {"model": EMBEDDING_MODEL, "dims": EMBEDDING_DIMENSIONS},
                    "sectors": [], "docs": [], "size_bytes": (root / "orfaos.json.gz").stat().st_size}), encoding="utf-8")
                col = _col()
                for i in range(0, len(ids), BATCH):
                    col.delete(ids=ids[i:i + BATCH])
                _prune_auto()
            done["orphans"] += len(ids)
            agent_store.audit("base.limpar_orfaos", bid, f"{len(ids)} trechos")
        if it["kind"] == "stuck" and "stuck" in kinds:
            d = admin_db.get_document(it["doc_id"])
            if d is not None and d.replaces_id:  # troca interrompida: o antigo continua valendo, descarta o temporário
                Path(d.file_path).unlink(missing_ok=True)
                admin_db.set_replaces(d.id, None)
            admin_db.update_status(it["doc_id"], "error", error_msg="Indexação interrompida. Reindexe ou envie o arquivo de novo.")
            done["stuck"] += 1
    return done


# ---------------------------------------------------------------------------
# Teste de busca
# ---------------------------------------------------------------------------
def search_test(slug: str, query: str, k: int = 6) -> List[Dict[str, Any]]:
    by_slug, _ = _dept_maps()
    if slug not in by_slug:
        raise SafetyError("Setor não encontrado.")
    check_embedding_guard()
    res = _col().query(query_embeddings=[embed_text(query)], n_results=k, where={"department": by_slug[slug]},
                       include=["documents", "metadatas", "distances"])
    out = []
    for doc, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
        out.append({"file": meta.get("source_file", "?"), "chunk": meta.get("chunk_index"),
                    "distance": round(float(dist), 3), "text": doc[:500]})
    return out
