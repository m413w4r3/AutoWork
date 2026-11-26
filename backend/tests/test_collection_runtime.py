from __future__ import annotations

from typing import cast

from cti_app.application.blob_storage import BlobStore
from cti_app.application.persistence import UnitOfWorkFactory
from cti_app.config import Settings
from cti_app.infrastructure.collection_runtime import create_subject_collection_service


def test_collection_runtime_applies_the_configured_source_media_cap() -> None:
    settings = Settings(
        _env_file=None,
        production_source_media_max_images_per_subject=17,
    )
    service = create_subject_collection_service(
        settings=settings,
        uow_factory=cast(UnitOfWorkFactory, lambda: None),
        blob_store=cast(BlobStore, object()),
        model_gateway=None,
    )

    assert service.source_media_archiver.max_images_per_subject == 17
