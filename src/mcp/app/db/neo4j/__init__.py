# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Neo4j data layer — re-exports all public functions for backward compatibility."""

__all__ = [
    # schema
    "init_schema",
    # artifacts
    "UNKNOWN_WRITER", "add_writer", "claim_removal", "release_removal", "create_artifact", "delete_artifact", "find_artifact_by_filename",
    "find_artifact_by_external_id", "find_artifact_by_permanode_id", "find_artifact_by_source_path",
    "get_artifact_citation", "bind_permanode_id", "link_upload", "get_artifact_versions",
    "update_artifact", "get_artifact", "get_quality_scores",
    "get_verification_report", "save_verification_report",
    "count_artifacts", "list_artifacts", "recategorize_artifact", "set_artifact_properties",
    "update_artifact_summary",
    # relationships
    "create_relationship", "find_related_artifacts",
    "discover_relationships", "_parse_keywords", "_extract_references",
    "write_has_attachment",
    # taxonomy
    "get_taxonomy", "create_domain", "create_sub_category",
    "list_tags", "count_tags", "update_artifact_taxonomy",
    # memory (Phase 44 Part 2)
    "ensure_memory_schema", "create_memory_node", "update_memory_access",
    "archive_memory", "link_memory_to_artifact",
    # wikilinks (RAG Cycle C2.1)
    "write_wikilink_edge", "resolve_pending_artifacts",
    # entity (Phase 4.3 — re-ingest hygiene)
    "remove_mentions_for_artifact",
    # facts (bi-temporal :Fact layer — Phase C)
    "write_facts",
]

from app.db.neo4j.artifacts import (  # noqa: F401,E402
    UNKNOWN_WRITER,
    add_writer,
    bind_permanode_id,
    claim_removal,
    count_artifacts,
    create_artifact,
    delete_artifact,
    find_artifact_by_external_id,
    find_artifact_by_filename,
    find_artifact_by_permanode_id,
    find_artifact_by_source_path,
    get_artifact,
    get_artifact_citation,
    get_artifact_versions,
    get_quality_scores,
    get_verification_report,
    link_upload,
    list_artifacts,
    recategorize_artifact,
    release_removal,
    save_verification_report,
    set_artifact_properties,
    update_artifact,
    update_artifact_summary,
)
from app.db.neo4j.entity import remove_mentions_for_artifact  # noqa: F401,E402
from app.db.neo4j.facts import write_facts  # noqa: F401,E402
from app.db.neo4j.memory import (  # noqa: F401,E402
    archive_memory,
    create_memory_node,
    ensure_memory_schema,
    link_memory_to_artifact,
    update_memory_access,
)
from app.db.neo4j.relationships import (  # noqa: F401,E402
    _extract_references,
    _parse_keywords,
    create_relationship,
    discover_relationships,
    find_related_artifacts,
    write_has_attachment,
)
from app.db.neo4j.schema import init_schema  # noqa: F401,E402
from app.db.neo4j.taxonomy import (  # noqa: F401,E402
    count_tags,
    create_domain,
    create_sub_category,
    get_taxonomy,
    list_tags,
    update_artifact_taxonomy,
)
from app.db.neo4j.wikilinks import (  # noqa: F401,E402
    resolve_pending_artifacts,
    write_wikilink_edge,
)
