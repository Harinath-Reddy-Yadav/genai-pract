import csv
import json
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_groq import ChatGroq
from langchain_ollama import OllamaEmbeddings
from langchain_pymupdf_layout import PyMuPDFLayoutLoader
from langchain_text_splitters import RecursiveCharacterTextSplitter

from genai_pract.config import settings

BASE_DIR = Path(__file__).resolve().parent
DOCS_DIR = BASE_DIR.parent.parent / "Documents"
DB_PATH = BASE_DIR / "chat_memory1.db"
PDF_PATH = DOCS_DIR / "genai_architecture_guide.pdf"
VECTORSTORE_DIR = DOCS_DIR / "my_basic_rag"
ALL_DOCS_VECTORSTORE_DIR = DOCS_DIR / "all_docs_rag"


def init_db() -> None:
    """Create the SQLite chat_history table if it does not exist."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_history(
                session_id TEXT,
                role TEXT,
                context TEXT
            )
            """
        )


def save_message(session_id: str, role: str, content: str) -> None:
    """Persist a single chat turn to SQLite."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO chat_history VALUES (?, ?, ?)",
            (session_id, role, content),
        )


def load_chat_history(session_id: str) -> list[BaseMessage]:
    """Load persisted messages for a session_id."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT role, context FROM chat_history WHERE session_id = ?",
            (session_id,),
        ).fetchall()

    history: list[BaseMessage] = []
    for role, content in rows:
        if role == "human":
            history.append(HumanMessage(content=content))
        elif role == "ai":
            history.append(AIMessage(content=content))
    return history


def get_all_sessions() -> list[str]:
    """Return distinct stored session IDs."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT DISTINCT session_id FROM chat_history ORDER BY session_id DESC"
        ).fetchall()
    return [row[0] for row in rows]


@st.cache_resource
def load_vectorstore() -> Chroma:
    """Load the persisted Chroma store, or build it if empty."""
    embedding_model = OllamaEmbeddings(model="qwen3-embedding:8b")
    vector_store = Chroma(
        collection_name="my_basic_rag",
        embedding_function=embedding_model,
        persist_directory=str(VECTORSTORE_DIR),
    )
    if vector_store._collection.count() == 0:
        loader = PyMuPDFLayoutLoader(file_path=PDF_PATH, layout_chunking="section")
        documents = loader.load()
        text_splitter = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=100)
        chunks = text_splitter.split_documents(documents)
        vector_store.add_documents(chunks)
    return vector_store


@st.cache_resource
def load_llm() -> ChatGroq:
    """Initialize the ChatGroq LLM."""
    os.environ["GROQ_API_KEY"] = settings.GROQ_API_KEY.get_secret_value()
    return ChatGroq(model="qwen/qwen3.8-27b", max_tokens=500)


PROMPT = ChatPromptTemplate.from_messages([
    SystemMessage(
        content=(
            "You are a helpful conversational AI Assistant.\n"
            "- For greetings, small talk, or when the user introduces themselves "
            "(e.g., sharing their name), respond naturally and politely.\n"
            "- Answer questions using the provided context and the conversation history.\n"
            "- If the user asks a factual question whose answer is not in the provided "
            "context or conversation history, just say: "
            "\"I don't have that info with me. Sorry!!\""
        )
    ),
    MessagesPlaceholder(variable_name="chat_history"),
    ("human", "Context:\n{context}\n\nQuestion: {question}"),
])


def build_context_with_source(retrieved_docs: list[Document]) -> dict[str, Any]:
    """Format retrieved chunks into a prompt context string and source list."""
    chunks = []
    sources = []

    for i, doc in enumerate(retrieved_docs, start=1):
        page = doc.metadata.get("page", "N/A")
        source = doc.metadata.get("source", "pdf")

        chunks.append(f"Chunk {i}:\n{doc.page_content}")
        sources.append({
            "Chunk": i,
            "page": page,
            "source": source,
            "content": doc.page_content,
        })

    return {"context_text": "\n\n".join(chunks), "sources": sources}


def conversational_rag(
    user_input: str,
    chat_history: list[BaseMessage],
    retriever: Any,
    llm: ChatGroq,
) -> tuple[AIMessage, list[dict[str, Any]]]:
    """Retrieve context and invoke the LLM with conversation history."""
    docs = retriever.invoke(user_input)
    context_with_source = build_context_with_source(docs)
    context = context_with_source["context_text"]
    sources = context_with_source["sources"]

    messages = PROMPT.invoke({
        "question": user_input,
        "context": context,
        "chat_history": chat_history,
    })
    response = llm.invoke(messages)
    return response, sources

def load_all_documents() -> list[Document]:
    """Load supported documents (.pdf, .md, .txt, .csv, .json, .xlsx) from DOCS_DIR."""
    all_documents: list[Document] = []
    for file_path in sorted(DOCS_DIR.iterdir()):
        if not file_path.is_file():
            continue

        ext = file_path.suffix.lower()
        if ext == ".pdf":
            loader = PyMuPDFLayoutLoader(file_path=file_path, layout_chunking="section")
            all_documents.extend(loader.load())
        elif ext in {".md", ".txt"}:
            all_documents.append(
                Document(
                    page_content=file_path.read_text(encoding="utf-8"),
                    metadata={"source": str(file_path)},
                )
            )
        elif ext == ".csv":
            with file_path.open("r", encoding="utf-8", newline="") as f:
                for idx, row in enumerate(csv.DictReader(f)):
                    content = "\n".join(f"{k}: {v}" for k, v in row.items())
                    all_documents.append(
                        Document(
                            page_content=content,
                            metadata={"source": str(file_path), "row": idx},
                        )
                    )
        elif ext == ".json":
            data = json.loads(file_path.read_text(encoding="utf-8"))
            all_documents.append(
                Document(
                    page_content=json.dumps(data, indent=2),
                    metadata={"source": str(file_path)},
                )
            )
        elif ext in {".xlsx", ".xls"}:
            sheets = pd.read_excel(file_path, sheet_name=None)
            for sheet_name, df in sheets.items():
                all_documents.append(
                    Document(
                        page_content=df.to_csv(index=False),
                        metadata={"source": str(file_path), "sheet": sheet_name},
                    )
                )
    return all_documents


@st.cache_resource
def all_docs_vector_store() -> Chroma:
    """Load or build the Chroma store across all files in DOCS_DIR."""
    embedding_model = OllamaEmbeddings(model="qwen3-embedding:8b")
    vector_store = Chroma(
        collection_name="all_docs_rag",
        embedding_function=embedding_model,
        persist_directory=str(ALL_DOCS_VECTORSTORE_DIR),
    )
    if vector_store._collection.count() == 0:
        documents = load_all_documents()
        text_splitter = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=100)
        chunks = text_splitter.split_documents(documents)
        vector_store.add_documents(chunks)
    return vector_store


def main() -> None:
    st.set_page_config(page_title="Conversational RAG", layout="wide")
    st.title("Conversational RAG with Memory")

    init_db()

    if "session_id" not in st.session_state:
        st.session_state.session_id = str(uuid.uuid4())
        st.session_state.chat_history = []

    # Sidebar
    st.sidebar.title("Knowledge Base")
    kb_mode = st.sidebar.radio(
        "Select document source",
        ["PDF Only", "All Documents"],
        key="kb_mode",
    )

    st.sidebar.title("Chats")
    if st.sidebar.button("New Chat", key="new_chat_btn"):
        st.session_state.session_id = str(uuid.uuid4())
        st.session_state.chat_history = []

    st.sidebar.markdown("Previous Conversations")
    for sid in get_all_sessions():
        if st.sidebar.button(sid[:8], key=f"session_{sid}"):
            st.session_state.session_id = sid
            st.session_state.chat_history = load_chat_history(sid)

    session_id = st.session_state.session_id

    if "chat_history" not in st.session_state:
        st.session_state.chat_history = load_chat_history(session_id)

    vector_store = (
        all_docs_vector_store() if kb_mode == "All Documents" else load_vectorstore()
    )
    retriever = vector_store.as_retriever(
        search_type="mmr",
        search_kwargs={"k": 2, "lambda_mult": 0.50},
    )
    llm = load_llm()

    # Chat Window
    for msg in st.session_state.chat_history:
        if isinstance(msg, HumanMessage):
            st.chat_message("user").write(msg.content)
        elif isinstance(msg, AIMessage):
            st.chat_message("assistant").write(msg.content)

    user_input = st.chat_input("Ask a question from your documents")
    if user_input:
        st.chat_message("user").write(user_input)
        save_message(session_id, "human", user_input)

        response, sources = conversational_rag(
            user_input,
            st.session_state.chat_history,
            retriever,
            llm,
        )

        st.chat_message("assistant").write(response.content)
        with st.expander("Sources"):
            for src in sources:
                st.markdown(f"**Chunk {src['Chunk']}** (Page {src['page']}) — `{src['source']}`")
                st.caption(src["content"])

        save_message(session_id, "ai", response.content)
        st.session_state.chat_history.append(HumanMessage(content=user_input))
        st.session_state.chat_history.append(AIMessage(content=response.content))


if __name__ == "__main__":
    main()
