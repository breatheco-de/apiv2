from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from breathecode.payments.models import Consumable, PlanFinancing, PlanServiceItem, Service, ServiceItem
from breathecode.provisioning.models import ProvisioningLLM, ProvisioningVPS
from breathecode.provisioning.tasks import deprovision_plan_financing_third_party


def _attach_consumable(bc, model, *, service_item=None, valid_until=None):
    si = service_item or model.service_item
    consumable = bc.database.create(
        consumable={
            "how_many": 1,
            "user_id": model.user.id,
            "service_item_id": si.id,
            "valid_until": valid_until or (timezone.now() - timedelta(days=1)),
        }
    ).consumable
    Consumable.objects.filter(id=consumable.id).update(plan_financing_id=model.plan_financing.id)
    return consumable


def _attach_vps(model, consumable):
    return ProvisioningVPS.objects.create(
        user=model.user,
        academy=model.academy,
        consumed_consumable=consumable,
        status=ProvisioningVPS.VPS_STATUS_ACTIVE,
    )


def _attach_llm(model):
    return ProvisioningLLM.objects.create(
        user=model.user,
        academy=model.academy,
        status=ProvisioningLLM.STATUS_ACTIVE,
    )


def _financing_with_vps(bc, *, status: str, plan_expires_at, with_consumable: bool = True, with_vps_machine: bool = True):
    model = bc.database.create(
        academy=1,
        user=1,
        plan={"is_renewable": False, "time_of_life": 12, "time_of_life_unit": "MONTH"},
        plan_financing={
            "status": status,
            "plan_expires_at": plan_expires_at,
            "valid_until": plan_expires_at,
            "next_payment_at": plan_expires_at,
            "how_many_installments": 1,
            "installments_paid": 1,
        },
        service={"type": "VOID", "slug": "vps_server", "consumer": "VPS_SERVER"},
        service_item={"how_many": 1},
        plan_service_item=True,
    )
    if with_consumable:
        consumable = _attach_consumable(bc, model, valid_until=plan_expires_at - timedelta(days=1))
        if with_vps_machine:
            _attach_vps(model, consumable)
    return model


def _attach_plan_service(plan, *, slug: str, consumer: str):
    service = Service.objects.create(slug=slug, type=Service.Type.VOID, consumer=consumer)
    service_item = ServiceItem.objects.create(service=service, how_many=1)
    return PlanServiceItem.objects.create(plan=plan, service_item=service_item)


def _financing_with_third_party_services(bc, *, status: str, plan_expires_at):
    model = _financing_with_vps(bc, status=status, plan_expires_at=plan_expires_at)
    plan = model.plan_financing.plans.first()
    llm_psi = _attach_plan_service(plan, slug="llm-budget", consumer=Service.Consumer.LLM_BUDGET)
    copilot_psi = _attach_plan_service(plan, slug="github-copilot", consumer=Service.Consumer.GITHUB_COPILOT)
    _attach_consumable(bc, model, service_item=llm_psi.service_item, valid_until=plan_expires_at - timedelta(days=1))
    _attach_consumable(
        bc, model, service_item=copilot_psi.service_item, valid_until=plan_expires_at - timedelta(days=1)
    )
    _attach_llm(model)
    return model


@pytest.mark.django_db
@patch("breathecode.provisioning.tasks.deprovision_service")
def test_emits_deprovision_when_fully_paid_and_grace_passed(mock_signal, bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
    )

    deprovision_plan_financing_third_party(model.plan_financing.id)

    mock_signal.send_robust.assert_called_once()
    kwargs = mock_signal.send_robust.call_args.kwargs
    assert kwargs["user_id"] == model.user.id
    assert kwargs["context"]["plan_financing_id"] == model.plan_financing.id
    assert kwargs["context"]["academy_id"] == model.academy.id


@pytest.mark.django_db
@patch("breathecode.provisioning.tasks.deprovision_service")
def test_skips_when_not_fully_paid(mock_signal, bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.ACTIVE,
        plan_expires_at=timezone.now() - timedelta(days=30),
    )

    deprovision_plan_financing_third_party(model.plan_financing.id)

    mock_signal.send_robust.assert_not_called()


@pytest.mark.django_db
@patch("breathecode.provisioning.tasks.deprovision_service")
def test_skips_when_grace_window_is_still_open(mock_signal, bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() + timedelta(days=30),
    )

    deprovision_plan_financing_third_party(model.plan_financing.id)

    mock_signal.send_robust.assert_not_called()


@pytest.mark.django_db
@patch("breathecode.provisioning.tasks.deprovision_service")
def test_skips_catalog_service_without_consumable_on_pf(mock_signal, bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
        with_consumable=False,
    )

    with patch("breathecode.provisioning.actions.get_service_deprovisioner", return_value=lambda **kwargs: None):
        deprovision_plan_financing_third_party(model.plan_financing.id)

    mock_signal.send_robust.assert_not_called()


@pytest.mark.django_db
@patch("breathecode.provisioning.tasks.deprovision_service")
def test_emits_vps_when_consumable_even_without_machine(mock_signal, bc):
    """Execute path gates on consumable only; the handler no-ops if no VPS rows."""
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
        with_vps_machine=False,
    )

    with patch("breathecode.provisioning.actions.get_service_deprovisioner", return_value=lambda **kwargs: None):
        deprovision_plan_financing_third_party(model.plan_financing.id)

    mock_signal.send_robust.assert_called_once()
    assert mock_signal.send_robust.call_args.kwargs["instance"].slug == "vps_server"


@pytest.mark.django_db
@patch("breathecode.provisioning.tasks.deprovision_service")
def test_emits_llm_when_consumable_even_without_provisioning_llm(mock_signal, bc):
    """Execute path gates on consumable only; litellm teardown no-ops without ProvisioningLLM."""
    model = bc.database.create(
        academy=1,
        user=1,
        plan={"is_renewable": False, "time_of_life": 12, "time_of_life_unit": "MONTH"},
        plan_financing={
            "status": PlanFinancing.Status.FULLY_PAID,
            "plan_expires_at": timezone.now() - timedelta(days=30),
            "valid_until": timezone.now() - timedelta(days=30),
            "next_payment_at": timezone.now() - timedelta(days=30),
            "how_many_installments": 1,
            "installments_paid": 1,
        },
        service={"type": "VOID", "slug": "llm-budget", "consumer": "LLM_BUDGET"},
        service_item={"how_many": 1},
        plan_service_item=True,
    )
    _attach_consumable(bc, model, valid_until=timezone.now() - timedelta(days=31))

    with patch("breathecode.provisioning.actions.get_service_deprovisioner", return_value=lambda **kwargs: None):
        deprovision_plan_financing_third_party(model.plan_financing.id)

    mock_signal.send_robust.assert_called_once()
    assert mock_signal.send_robust.call_args.kwargs["instance"].slug == "llm-budget"


@pytest.mark.django_db
@patch("breathecode.provisioning.tasks.deprovision_service")
def test_emits_all_third_party_services_and_keeps_fully_paid(mock_signal, bc):
    """After grace: VPS/LLM/Copilot get deprovision_service; financing stays FULLY_PAID."""
    model = _financing_with_third_party_services(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
    )

    with patch("breathecode.provisioning.actions.get_service_deprovisioner", return_value=lambda **kwargs: None):
        deprovision_plan_financing_third_party(model.plan_financing.id)

    assert mock_signal.send_robust.call_count == 3
    emitted_slugs = {call.kwargs["instance"].slug for call in mock_signal.send_robust.call_args_list}
    assert emitted_slugs == {"vps_server", "llm-budget", "github-copilot"}
    for call in mock_signal.send_robust.call_args_list:
        assert call.kwargs["user_id"] == model.user.id
        assert call.kwargs["context"]["plan_financing_id"] == model.plan_financing.id
        assert call.kwargs["context"]["academy_id"] == model.academy.id

    model.plan_financing.refresh_from_db()
    assert model.plan_financing.status == PlanFinancing.Status.FULLY_PAID
