"""Phase 03: server-side AI gateway and full-series semantic RAG.

* ``contract``  – Branch's Phase 10/11 contract (persona, schemas, limits), generated, hash-pinned
* ``upstream``  – swappable OpenAI-compatible chat upstream, plus the offline cassette fake
* ``embedder``  – OpenAI-compatible embeddings (self-hosted TEI), plus the deterministic fake
* ``canon``     – reads a project's head revision from the encrypted vault (in memory only)
* ``indexer``   – incremental indexing jobs (run by ``python -m app.worker``)
* ``retriever`` – exact per-user KNN, MMR, anchors, verified excerpts
* ``prompts``   – one persona, five specialists (Ask has its own conversation role), the writer brief
* ``guard``     – server pre-validation of every generation
* ``service``   – the gateway operations behind ``/api/v1/ai/*``
"""
