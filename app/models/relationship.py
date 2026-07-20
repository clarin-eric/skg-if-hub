"""ORM model for the `relationship` table.

Each row represents a directed edge in the knowledge graph:
  source → [relation_type] → target

Three relation vocabularies are mixed in this table:

  Scholix 3.0 / DataCite — ResearchProduct ↔ ResearchProduct edges
    discovered via Scholexplorer; provenance = "scholexplorer"

  SKG-IF ext-srv — Service → Organisation / Venue / RI edges
    discovered via the Services/Organisations/Venues query endpoint;
    provenance = "query_endpoint"

  Agent resolution — ResearchProduct → Person / Organisation edges
    resolved from creator/funder JSONB fields when a stable identifier
    (ORCID, ROR) is present; provenance = "agent_resolution"

The `UNIQUE(source_id, target_id, relation_type)` constraint means the same pair of
objects can be linked by multiple relation types, but the same typed link is never
duplicated.

RDF materialisation maps relation types to SKG-IF / ext-srv predicate URIs in
`scripts/export_triples.py` and `schemas/skg_if.py`.
"""

from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Integer, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# Relation type vocabulary — three groups:

# ResearchProduct ↔ ResearchProduct  (Scholix 3.0 / DataCite)
_SCHOLIX_TYPES = (
    "Cites",
    "IsSupplementTo",
    "IsRelatedTo",
    "References",
    "IsNewVersionOf",
    "IsPartOf",
    "HasPart",
    "IsDocumentedBy",
    "IsCompiledBy",
    "IsVariantFormOf",
    "IsDerivedFrom",
    "IsSourceOf",
    "IsObsoletedBy",
    "IsReferencedBy",
    "IsSupplementedBy",
)

# Service → Organisation / Venue / RI  (SKG-IF ext-srv)
_SERVICE_TYPES = (
    "HasOrganisation",            # relevant_organisations — generic fallback
    "HasHostingOrganisation",     # srv:hasHostingOrganisation
    "HasResearchInfrastructure",  # srv:isPartOfResearchInfrastructure
    "HasVenue",                   # srv:hasVenue
)

# ResearchProduct / Service → Agent  (skg-if-hub Agent resolution)
_AGENT_TYPES = (
    "HasContributor",   # → Person or Organisation (creator/contributor)
    "HasFunder",        # → Organisation (funder via projects)
    "HasAffiliation",   # → Organisation (creator's institutional affiliation)
)

RELATION_TYPES = _SCHOLIX_TYPES + _SERVICE_TYPES + _AGENT_TYPES

# Which process asserted this edge.
PROVENANCE_VALUES = (
    "scholexplorer",     # Scholexplorer link discovery
    "openaire",          # OpenAIRE Graph API
    "openalex",          # OpenAlex API
    "query_endpoint",    # SKG-IF ext-srv query endpoint
    "agent_resolution",  # Resolved from creator/funder JSONB
    "source_endpoint",   # related_products from a SKG-IF source endpoint response
)


class Relationship(Base):
    """A directed edge between two DigitalObjects.

    Created by `services/enrichment.upsert_relationship` using ON CONFLICT DO NOTHING,
    so duplicate inserts are safe.
    Materialized as RDF triples by `scripts/export_triples.build_graph`.
    """

    __tablename__ = "relationship"
    __table_args__ = (
        # Prevents duplicate typed edges; multiple relation types between the same
        # pair are allowed (e.g. a paper can both Cite and be a Supplement to a dataset).
        UniqueConstraint("source_id", "target_id", "relation_type", name="uq_relationship_edge"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # The "from" node — typically the source dataset being enriched.
    source_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("digital_object.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # The "to" node — the related publication, dataset, or software.
    target_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("digital_object.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # Scholix/DataCite relation type string — one of RELATION_TYPES above.
    relation_type: Mapped[str] = mapped_column(Text, nullable=False)

    # Which API asserted this edge — one of PROVENANCE_VALUES above.
    provenance: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
