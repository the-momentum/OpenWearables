import os
import tempfile
from pathlib import Path
from typing import Any
from uuid import UUID

from celery import shared_task
from sqlalchemy.orm import Session

from app.constants.celery_tasks import CeleryTask
from app.database import SessionLocal
from app.schemas.providers.apple.apple_xml import XMLParseStats
from app.schemas.sync_status import (
    SyncRunContext,
    SyncScope,
    SyncSource,
)
from app.services import event_record_service
from app.services.providers.apple.apple_xml.outcomes import (
    build_xml_outcomes,
    record_series_chunk,
    record_sleep_chunk_saved,
    record_workout_saved,
)
from app.services.providers.apple.apple_xml.xml_service import XMLService
from app.services.sdk.sleep_service import save_sleep
from app.services.sync_status_service import (
    emit_sync_completed,
    emit_sync_failed,
    emit_sync_started,
    new_run_id,
    run_status_from,
    try_record_data_types,
)
from app.services.timeseries_service import timeseries_service
from app.utils.context import sync_run_context
from app.utils.exceptions import public_error_text
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

_xml_outcomes = build_xml_outcomes


@shared_task(name=CeleryTask.PROCESS_XML_UPLOAD)
def process_xml_upload(file_contents: bytes, filename: str, user_id: str) -> dict[str, Any]:
    """
    Process XML file and import to Postgres database.

    Args:
        file_contents: XML file contents as bytes
        filename: Original filename
        user_id: User ID to associate with the data

    Returns:
        Dict with status, message, and import statistics
    """
    temp_xml_file = None

    try:
        user_uuid: UUID | None = UUID(user_id)
    except (ValueError, TypeError):
        user_uuid = None

    run_id = new_run_id(prefix="xml")
    run = SyncRunContext(run_id=run_id, source=SyncSource.XML_IMPORT, scope=SyncScope.HISTORICAL)
    if user_uuid is not None:
        emit_sync_started(
            user_uuid,
            "apple",
            run.source,
            scope=run.scope,
            run_id=run.run_id,
            message=f"Importing Apple Health XML file {filename}",
            metadata={"filename": filename},
        )

    with (
        sync_run_context(run),
        SessionLocal() as db,
    ):
        try:
            # A unique name per task: concurrent uploads share the filename (every iPhone
            # exports "export.xml"), and a shared path would mix their contents.
            fd, temp_xml_file = tempfile.mkstemp(prefix="temp_import_", suffix=".xml")
            with os.fdopen(fd, "wb") as f:
                f.write(file_contents)

            stats = _import_xml_data(db, temp_xml_file, user_id)

            if user_uuid is not None:
                outcomes = _xml_outcomes(stats)
                # Before the run's terminal event so consumers acting on sync.completed
                # already see every per-type outcome in sync history.
                try_record_data_types(run.run_id, outcomes, scope=run.scope)
                emit_sync_completed(
                    user_uuid,
                    "apple",
                    run.source,
                    scope=run.scope,
                    run_id=run.run_id,
                    status=run_status_from(outcomes),
                    message="Apple Health XML import completed",
                    items_processed=stats.total_items_processed(),
                    metadata={"filename": filename},
                )

            return {
                "user_id": user_id,
                "status": "success",
                "message": "Import completed successfully",
                "stats": {
                    "records_processed": stats.records.processed,
                    "records_skipped": stats.records.skipped,
                    "workouts_processed": stats.workouts.processed,
                    "workouts_skipped": stats.workouts.skipped,
                    "sleep_processed": stats.sleep.processed,
                    "sleep_skipped": stats.sleep.skipped,
                    "skip_reasons": stats.get_skip_summary(),
                },
            }

        except Exception as e:
            db.rollback()
            if user_uuid is not None:
                emit_sync_failed(
                    user_uuid,
                    "apple",
                    run.source,
                    scope=run.scope,
                    run_id=run.run_id,
                    error=public_error_text(e),
                    message=f"Apple Health XML import failed: {filename}",
                    metadata={"filename": filename},
                )
            logger.error(
                "Failed to import XML file",
                exc_info=e,
                provider="apple_xml",
                task="process_xml_upload",
                filename=filename,
                user_id=user_id,
            )
            raise e

        finally:
            if temp_xml_file and os.path.exists(temp_xml_file):
                os.remove(temp_xml_file)


def _import_xml_data(db: Session, xml_path: str, user_id: str) -> XMLParseStats:
    """
    Parse XML file and import data to database using XMLService.

    Args:
        db: Database session
        xml_path: Path to the XML file
        user_id: User ID to associate with the data

    Returns:
        XMLParseStats with parsing statistics
    """
    xml_service = XMLService(Path(xml_path))

    for time_series_records, workouts, sync_request in xml_service.parse_xml(user_id):
        if xml_service.stats.workouts_saved is None:
            xml_service.stats.workouts_saved = 0
        if xml_service.stats.sleep_saved is None:
            xml_service.stats.sleep_saved = 0

        for record, detail in workouts:
            try:
                created_record = event_record_service.create(db, record)
                detail_for_record = detail.model_copy(update={"record_id": created_record.id})
                event_record_service.create_detail(db, detail_for_record)
                record_workout_saved(xml_service.stats, record)
            except Exception as e:
                logger.error(
                    "Failed to save workout record - skipping",
                    exc_info=e,
                    provider="apple_xml",
                    task="process_xml_upload",
                    record_type=record.type if hasattr(record, "type") else "unknown",
                    user_id=user_id,
                )
                xml_service.stats.workouts.skip(f"db_error:{type(e).__name__}")

        if time_series_records:
            counts = timeseries_service.bulk_create_samples(db, time_series_records)
            record_series_chunk(xml_service.stats, counts)
            db.commit()

        if sync_request and sync_request.data.sleep and save_sleep(db, sync_request, user_id):
            record_sleep_chunk_saved(xml_service.stats, sync_request.data.sleep)

    return xml_service.stats
