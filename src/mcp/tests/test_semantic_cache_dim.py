"""Verify the configured embedding model default.

The HNSW-dim fixtures retired with the 2026-05-08 chromadb-backed
semantic_cache rewrite — chroma resolves the index dim from the first
upsert, so there is no module-level ``_HNSW_DIM`` to assert against.
The embedding-model default check stays here because the cache and the
KB collections both rely on it.
"""
import os


def test_embedding_model_default_is_arctic():
    """EMBEDDING_MODEL should default to Snowflake Arctic v1.5."""
    import importlib

    import config.settings as settings_mod

    env_backup = os.environ.pop("EMBEDDING_MODEL", None)
    # A reload rebinds every name in the module. Modules that imported a name
    # such as CONSUMER_REGISTRY keep the old object, so later tests that patch
    # one copy and read the other fail. Put the original objects back.
    namespace = dict(vars(settings_mod))
    try:
        importlib.reload(settings_mod)
        assert settings_mod.EMBEDDING_MODEL == "Snowflake/snowflake-arctic-embed-m-v1.5"
    finally:
        vars(settings_mod).clear()
        vars(settings_mod).update(namespace)
        if env_backup is not None:
            os.environ["EMBEDDING_MODEL"] = env_backup
