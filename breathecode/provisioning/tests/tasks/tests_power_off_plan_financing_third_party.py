"""Tests for power_off_plan_financing_third_party (no schedule)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from breathecode.payments.models import Consumable, PlanFinancing, PlanServiceItem, Service, ServiceItem
from breathecode.provisioning.models import ProvisioningLLM, ProvisioningVPS
from breathecode.provisioning.tasks import power_off_plan_financing_third_party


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
    ProvisioningLLM.objects.create(
        user=model.user,
        academy=model.academy,
        status=ProvisioningLLM.STATUS_ACTIVE,
    )
    return model


def _power_off_for_vps_only(handler):
    return lambda slug: handler if slug == "vps_server" else None


@pytest.mark.django_db
def test_calls_power_off_when_fully_paid_and_window_passed(bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
    )
    handler = MagicMock()

    with patch(
        "breathecode.provisioning.actions.get_service_power_off",
        side_effect=_power_off_for_vps_only(handler),
    ):
        power_off_plan_financing_third_party(model.plan_financing.id)

    handler.assert_called_once_with(
        user_id=model.user.id,
        context={
            "academy_id": model.academy.id,
            "plan_financing_id": model.plan_financing.id,
        },
    )


@pytest.mark.django_db
def test_skips_when_not_fully_paid(bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.ACTIVE,
        plan_expires_at=timezone.now() - timedelta(days=30),
    )
    handler = MagicMock()

    with patch(
        "breathecode.provisioning.actions.get_service_power_off",
        side_effect=_power_off_for_vps_only(handler),
    ):
        power_off_plan_financing_third_party(model.plan_financing.id)

    handler.assert_not_called()


@pytest.mark.django_db
def test_skips_when_power_off_window_is_still_open(bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() + timedelta(days=30),
    )
    handler = MagicMock()

    with patch(
        "breathecode.provisioning.actions.get_service_power_off",
        side_effect=_power_off_for_vps_only(handler),
    ):
        power_off_plan_financing_third_party(model.plan_financing.id)

    handler.assert_not_called()


@pytest.mark.django_db
def test_skips_when_vps_catalog_but_no_consumable_on_pf(bc):
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
        with_consumable=False,
    )
    handler = MagicMock()

    with patch(
        "breathecode.provisioning.actions.get_service_power_off",
        side_effect=_power_off_for_vps_only(handler),
    ):
        power_off_plan_financing_third_party(model.plan_financing.id)

    handler.assert_not_called()


@pytest.mark.django_db
def test_calls_power_off_when_vps_consumable_even_without_machine(bc):
    """Execute path gates on consumable only; the handler no-ops if no VPS rows."""
    model = _financing_with_vps(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
        with_vps_machine=False,
    )
    handler = MagicMock()

    with patch(
        "breathecode.provisioning.actions.get_service_power_off",
        side_effect=_power_off_for_vps_only(handler),
    ):
        power_off_plan_financing_third_party(model.plan_financing.id)

    handler.assert_called_once()


@pytest.mark.django_db
def test_skips_llm_and_copilot_keeps_fully_paid(bc):
    """Only services with @service_power_off run; LLM/Copilot have none. Status stays FULLY_PAID."""
    model = _financing_with_third_party_services(
        bc,
        status=PlanFinancing.Status.FULLY_PAID,
        plan_expires_at=timezone.now() - timedelta(days=30),
    )
    handler = MagicMock()

    with patch(
        "breathecode.provisioning.actions.get_service_power_off",
        side_effect=_power_off_for_vps_only(handler),
    ):
        power_off_plan_financing_third_party(model.plan_financing.id)

    handler.assert_called_once()
    assert handler.call_args.kwargs["context"]["plan_financing_id"] == model.plan_financing.id
    model.plan_financing.refresh_from_db()
    assert model.plan_financing.status == PlanFinancing.Status.FULLY_PAID
