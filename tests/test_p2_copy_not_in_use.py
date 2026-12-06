"""A copy of a document the Journey no longer uses -- replaced by a newer
reading, removed, or found to belong to another booking -- is judged by its
evidence, not by its capture row, and nothing on it can be confirmed or
corrected (2026-12-06: a booking date corrected on a replaced booking docket
page failed late with VAC-VAL-003)."""
from __future__ import annotations

import json

import pytest
from conftest import delete_tenant_data
from p2_support import (
    add_evidence,
    add_extracted_field,
    add_page,
    add_ready_document,
    create_p2_journey,
    database_engine,
)
from sqlalchemy import text

from audit_core.db import set_tenant_context
from audit_core.errors import DocumentNotInUseError
from audit_core.uc03_p2_documents import apply_p2_field_correction, copy_in_use


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="p2niu")
    try:
        yield created
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def _sql(journey, sql, **params):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return connection.execute(text(sql), {"t": journey.tenant_id, "j": journey.journey_id, **params})


def _read_booking_form(journey, booking_date):
    """A booking form page read on its own: its capture row says CLASSIFIED,
    its evidence is ACTIVE, its booking date stored."""
    _, _, document = add_page(journey, page_number=1, status="READY")
    _sql(journey, "UPDATE auditcore.document_capture_v2_documents SET capture_status='CLASSIFIED' "
                  "WHERE tenant_id=:t AND di_document_id=:d", d=document)
    add_evidence(journey, di_document_id=document, document_type_key="booking_form")
    add_extracted_field(journey, di_document_id=document, field_key="booking_date", value=booking_date,
                        confidence=92.0)
    return document


def _state(journey, document):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return copy_in_use(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id,
                           document_id=document)


def _correct(journey, document, value):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return apply_p2_field_correction(
            connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id, document_id=document,
            field_key="booking_date", canonical_field_id="cf-booking_date", source_fact_version=1,
            new_value=value, actor_id=journey.actor_id, actor_role_code="PC", remarks=None)


def _stored(journey, document):
    value = _sql(journey, "SELECT effective_value FROM auditcore.journey_document_extracted_fields "
                          "WHERE tenant_id=:t AND di_document_id=:d AND field_key='booking_date'",
                 d=document).scalar_one()
    return json.loads(json.dumps(value))


def test_a_replaced_copy_refuses_a_correction_and_names_the_copy_in_use(journey):
    old = _read_booking_form(journey, "2006-11-18")
    # The page is sent again and read with the rest of the docket: the newer copy takes its
    # place. The old copy's capture row still reads CLASSIFIED, as on live.
    _sql(journey, "UPDATE auditcore.evidence SET association_status='SUPERSEDED', "
                  "void_reason='REPLACED_BY_NEWER_UPLOAD' WHERE tenant_id=:t AND di_document_id=:d", d=old)
    new = add_ready_document(journey, "booking_form", booking_date="2026-11-18")

    state = _state(journey, old)
    assert state["inUse"] is False and state["reason"] == "REPLACED"
    assert state["currentDocumentId"] == str(new)
    with pytest.raises(DocumentNotInUseError) as raised:
        _correct(journey, old, "2026-11-18")
    assert raised.value.status_code == 409 and raised.value.error_code == "VAC-CONFLICT-030"
    assert raised.value.extensions == {"currentDocumentId": str(new)}
    assert "replaced by a newer reading" in raised.value.detail
    assert _stored(journey, old) == "2006-11-18"


def test_removed_and_moved_copies_are_not_in_use_and_name_no_copy(journey):
    removed = _read_booking_form(journey, "2026-11-18")
    moved = _read_booking_form(journey, "2026-11-18")
    _sql(journey, "UPDATE auditcore.evidence SET association_status='VOIDED' "
                  "WHERE tenant_id=:t AND di_document_id=:d", d=removed)
    _sql(journey, "UPDATE auditcore.evidence SET association_status='FOREIGN' "
                  "WHERE tenant_id=:t AND di_document_id=:d", d=moved)
    assert _state(journey, removed)["reason"] == "REMOVED"
    assert _state(journey, moved)["reason"] == "OTHER_BOOKING"
    for document in (removed, moved):
        with pytest.raises(DocumentNotInUseError) as raised:
            _correct(journey, document, "2026-11-19")
        assert raised.value.extensions == {}


def test_a_page_still_being_read_and_a_restored_copy_are_in_use(journey):
    _, _, reading = add_page(journey, page_number=2, status="CLASSIFYING")
    assert _state(journey, reading)["inUse"] is True

    copy = _read_booking_form(journey, "2006-11-18")
    _sql(journey, "UPDATE auditcore.evidence SET association_status='SUPERSEDED' "
                  "WHERE tenant_id=:t AND di_document_id=:d", d=copy)
    assert _state(journey, copy)["inUse"] is False
    # The earlier copy is restored: its evidence is ACTIVE again, and it takes corrections.
    _sql(journey, "UPDATE auditcore.evidence SET association_status='ACTIVE' "
                  "WHERE tenant_id=:t AND di_document_id=:d", d=copy)
    assert _state(journey, copy)["inUse"] is True
    _correct(journey, copy, "2026-11-18")
    assert _stored(journey, copy) == "2026-11-18"
