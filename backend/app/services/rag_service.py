import fitz
import json
import uuid
import asyncio
from typing import List, AsyncGenerator
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from openai import AsyncOpenAI
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels
from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.config import settings
from app.models import Document

client = AsyncOpenAI(api_key=(settings.OPENAI_API_KEY or "").strip(), timeout=60.0)

# Clean environment variables to strip accidental spaces, newlines, or quotes
qdrant_host = (getattr(settings, "QDRANT_HOST", "localhost") or "").strip().strip('"').strip("'").rstrip("/")
qdrant_api_key = (getattr(settings, "QDRANT_API_KEY", None) or "").strip().strip('"').strip("'") or None

# Safe startup log to verify what Render actually loaded (never prints full key)
print(
    f"[QDRANT INIT] host={qdrant_host} | "
    f"key_len={len(qdrant_api_key) if qdrant_api_key else 0} | "
    f"key_prefix={qdrant_api_key[:12] if qdrant_api_key else 'None'}"
)

if qdrant_host.startswith("http://") or qdrant_host.startswith("https://"):
    qdrant = QdrantClient(
        url=qdrant_host,
        api_key=qdrant_api_key,
        timeout=60.0,
        prefer_grpc=False,
    )
else:
    qdrant = QdrantClient(
        host=qdrant_host,
        port=getattr(settings, "QDRANT_PORT", 6333),
        api_key=qdrant_api_key,
        timeout=60.0,
        prefer_grpc=False,
    )


class RAGService:
    @staticmethod
    def _ensure_collection_exists(collection_name: str):
        collections = qdrant.get_collections().collections
        exists = any(c.name == collection_name for c in collections)
        if not exists:
            qdrant.create_collection(
                collection_name=collection_name,
                vectors_config=qmodels.VectorParams(
                    size=1536,
                    distance=qmodels.Distance.COSINE,
                ),
            )

    @staticmethod
    async def _embed_in_batches(texts: List[str], batch_size: int = 50) -> List[List[float]]:
        """Embed chunks in smaller batches to avoid OpenAI timeouts / connection resets."""
        all_embeddings: List[List[float]] = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            for attempt in range(2):
                try:
                    response = await client.embeddings.create(
                        model="text-embedding-3-small",
                        input=batch,
                    )
                    all_embeddings.extend([data.embedding for data in response.data])
                    break
                except Exception:
                    if attempt == 1:
                        raise
                    await asyncio.sleep(1.5)
        return all_embeddings

    @staticmethod
    def _upsert_in_batches(collection_name: str, points: List[qmodels.PointStruct], batch_size: int = 32):
        """Upsert points to Qdrant in smaller batches to prevent [Errno 104] Connection reset by peer."""
        for i in range(0, len(points), batch_size):
            batch = points[i : i + batch_size]
            qdrant.upsert(collection_name=collection_name, points=batch)

    @staticmethod
    async def process_pdf_and_index(
        db: AsyncSession, user_id: UUID, file_bytes: bytes, filename: str
    ) -> Document:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        page_count = len(doc)

        raw_chunks = []
        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=2000,
            chunk_overlap=200,
        )

        for page_idx in range(page_count):
            page = doc.load_page(page_idx)
            text = page.get_text()
            if not text.strip():
                continue

            splits = text_splitter.split_text(text)
            for split in splits:
                raw_chunks.append({
                    "text": split,
                    "page_number": page_idx + 1,
                })

        doc.close()

        if not raw_chunks:
            raise ValueError("No extractable text found in PDF.")

        collection_name = f"user_{str(user_id).replace('-', '_')}"
        RAGService._ensure_collection_exists(collection_name)

        doc_id = uuid.uuid4()
        chunk_texts = [c["text"] for c in raw_chunks]

        # Batched embeddings with retry
        embeddings = await RAGService._embed_in_batches(chunk_texts, batch_size=50)

        points = []
        for idx, (chunk_data, embedding) in enumerate(zip(raw_chunks, embeddings)):
            point_id = str(uuid.uuid4())
            points.append(
                qmodels.PointStruct(
                    id=point_id,
                    vector=embedding,
                    payload={
                        "document_id": str(doc_id),
                        "filename": filename,
                        "page_number": chunk_data["page_number"],
                        "chunk_index": idx,
                        "text": chunk_data["text"],
                    },
                )
            )

        # Batched Qdrant upsert
        RAGService._upsert_in_batches(collection_name, points, batch_size=32)

        new_doc = Document(
            id=doc_id,
            user_id=user_id,
            filename=filename,
            file_size_bytes=len(file_bytes),
            page_count=page_count,
            chunk_count=len(points),
            qdrant_collection=collection_name,
        )
        db.add(new_doc)
        await db.commit()
        await db.refresh(new_doc)
        return new_doc

    @staticmethod
    async def generate_stream(prompt: str) -> AsyncGenerator[str, None]:
        response = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "You are DevMentor, an expert AI software engineering tutor."},
                {"role": "user", "content": prompt},
            ],
            stream=True,
        )
        async for chunk in response:
            token = chunk.choices[0].delta.content or ""
            if token:
                yield token

    @staticmethod
    async def query_notes_stream(
        user_id: UUID, query_text: str
    ) -> AsyncGenerator[str, None]:
        collection_name = f"user_{str(user_id).replace('-', '_')}"
        RAGService._ensure_collection_exists(collection_name)

        embed_res = await client.embeddings.create(
            model="text-embedding-3-small",
            input=query_text,
        )
        query_vector = embed_res.data[0].embedding

        search_res = qdrant.query_points(
            collection_name=collection_name,
            query=query_vector,
            limit=5,
        ).points

        context_blocks = []
        for hit in search_res:
            context_blocks.append(
                f"[Source: {hit.payload.get('filename')}, Page {hit.payload.get('page_number')}]: {hit.payload.get('text')}"
            )

        context_str = "\n\n".join(context_blocks) if context_blocks else "No relevant documents found."

        system_instruction = (
            "You are an AI assistant helping a developer answer questions using their uploaded PDF notes.\n"
            "Use the provided context below to answer accurately. Cite sources when appropriate.\n"
            "Respond in plain text without any Markdown formatting, asterisks (**), or hashtags (#).\n\n"
            f"--- CONTEXT FROM USER NOTES ---\n{context_str}"
        )

        response = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": query_text},
            ],
            stream=True,
        )

        async for chunk in response:
            token = chunk.choices[0].delta.content or ""
            if token:
                yield token