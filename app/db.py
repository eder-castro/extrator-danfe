"""Modelos do banco de dados.

Controle de concorrência no banco:
  * ``Nota.chave`` é UNIQUE -> duas importações simultâneas da mesma nota nunca
    geram duplicata (a segunda recebe IntegrityError e é marcada como "duplicada").
  * ``Nota.versao`` é usada como *optimistic lock* (version_id_col do SQLAlchemy):
    quando um XML substitui dados que vieram de um PDF, a atualização só é gravada
    se ninguém tiver alterado a nota no meio do caminho.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
    func,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import settings


def agora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Usuario(Base):
    __tablename__ = "usuarios"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    oid: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # id Microsoft
    email: Mapped[str] = mapped_column(String(255), index=True)
    nome: Mapped[str] = mapped_column(String(255), default="")
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    ultimo_login: Mapped[datetime] = mapped_column(DateTime, default=agora)


class Lote(Base):
    """Um 'envio': o conjunto de arquivos que o usuário arrastou de uma vez."""

    __tablename__ = "lotes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id"), index=True)
    nome: Mapped[str] = mapped_column(String(255), default="")
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    usuario: Mapped[Usuario] = relationship()
    arquivos: Mapped[list["Arquivo"]] = relationship(back_populates="lote", order_by="Arquivo.id")


class Arquivo(Base):
    __tablename__ = "arquivos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lote_id: Mapped[int] = mapped_column(ForeignKey("lotes.id"), index=True)
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id"), index=True)
    nome: Mapped[str] = mapped_column(String(500))
    tipo: Mapped[str] = mapped_column(String(10))  # xml | pdf
    caminho: Mapped[str] = mapped_column(String(1000), default="")
    # pendente | processando | ok | atualizada | duplicada | erro | ignorado
    status: Mapped[str] = mapped_column(String(20), default="pendente", index=True)
    mensagem: Mapped[str] = mapped_column(Text, default="")
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    processado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lote: Mapped[Lote] = relationship(back_populates="arquivos")
    vinculos: Mapped[list["ArquivoNota"]] = relationship(back_populates="arquivo")


class ArquivoNota(Base):
    """Notas encontradas em cada arquivo (um PDF pode conter várias DANFEs)."""

    __tablename__ = "arquivo_nota"
    arquivo_id: Mapped[int] = mapped_column(ForeignKey("arquivos.id"), primary_key=True)
    nota_id: Mapped[int] = mapped_column(ForeignKey("notas.id"), primary_key=True)
    # nova | atualizada | duplicada
    resultado: Mapped[str] = mapped_column(String(20))
    arquivo: Mapped[Arquivo] = relationship(back_populates="vinculos")
    nota: Mapped["Nota"] = relationship()


class Nota(Base):
    __tablename__ = "notas"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chave: Mapped[str] = mapped_column(String(44), unique=True, index=True)
    numero: Mapped[str] = mapped_column(String(20), default="")
    serie: Mapped[str] = mapped_column(String(5), default="")
    data_emissao: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    emitente_cnpj: Mapped[str] = mapped_column(String(20), default="", index=True)
    emitente_nome: Mapped[str] = mapped_column(String(255), default="")
    valor_total: Mapped[float] = mapped_column(default=0.0)
    origem: Mapped[str] = mapped_column(String(10))  # XML | PDF
    dados_json: Mapped[str] = mapped_column(Text)  # todos os campos + itens
    importado_por_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id"))
    importado_em: Mapped[datetime] = mapped_column(DateTime, default=agora)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, default=agora, onupdate=agora)
    versao: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    importado_por: Mapped[Usuario] = relationship()

    __mapper_args__ = {"version_id_col": versao}

    @property
    def dados(self) -> dict:
        return json.loads(self.dados_json)


_is_sqlite = settings.database_url.startswith("sqlite")
engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False, "timeout": 30} if _is_sqlite else {},
    pool_pre_ping=True,
)

if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")  # leitores não bloqueiam escritores
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(engine)


__all__ = [
    "Arquivo",
    "ArquivoNota",
    "Base",
    "Lote",
    "Nota",
    "SessionLocal",
    "Usuario",
    "agora",
    "engine",
    "func",
    "init_db",
    "select",
]
