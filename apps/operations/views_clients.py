"""Staff client list: search, plan filters, and naming a client's account manager."""

from __future__ import annotations

from django.contrib import messages
from django.db.models import Count, Q
from django.http import Http404, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.decorators import staff_permission_required
from apps.accounts.permissions import (
    CLIENT_MANAGE,
    CLIENT_VIEW,
    has_perm,
)
from apps.core.exceptions import DomainError
from apps.organizations.models import Organization
from apps.tasks.models import (
    OPEN_STATUSES,
)

from . import staff_access

CLIENTS_PER_PAGE = 50
CLIENT_PLAN_FILTERS = {"none": "No current plan", "1": "Starter", "2": "Growth", "3": "Dedicated"}
CLIENT_SHOW_FILTERS = {
    "open": "Has open requests",
    "needs-manager": "Dedicated without a manager",
    "pilot": "Founders Pilot",
}
CLIENT_QUERY_KEYS = ("q", "plan", "show", "page")


def _current_plan_rank(prefix: str = ""):
    """The rank of a business's plan while it is paid or in grace (0 when none), as a query
    expression. `prefix` is the path to the organization, e.g. "organization__"."""
    from django.db.models import Case, F, IntegerField, Value, When
    from django.utils import timezone

    now = timezone.now()
    sub = f"{prefix}subscription__"
    return Case(
        When(
            **{
                f"{sub}status": "active",
                f"{sub}period_start__lte": now,
                f"{sub}grace_until__gte": now,
            },
            then=F(f"{sub}plan__rank"),
        ),
        When(
            **{
                f"{sub}status": "active",
                f"{sub}period_start__lte": now,
                f"{sub}period_end__gte": now,
            },
            then=F(f"{sub}plan__rank"),
        ),
        default=Value(0),
        output_field=IntegerField(),
    )


def _client_search(query: str) -> Q:
    """Business name, or a member's name, email or phone. A Nigerian number typed as 0803...
    also matches its stored +234803... form."""
    condition = (
        Q(name__icontains=query)
        | Q(memberships__user__full_name__icontains=query)
        | Q(memberships__user__email__icontains=query)
    )
    digits = "".join(ch for ch in query if ch.isdigit())
    if len(digits) >= 4:
        condition |= Q(memberships__user__phone__contains=digits)
        if digits.startswith("0") and len(digits) >= 5:
            condition |= Q(memberships__user__phone__contains="234" + digits[1:])
    return condition


def _clients_query_string(source) -> str:
    """Only the Clients page's own filters, so a redirect back can't be pointed anywhere else."""
    kept = QueryDict(mutable=True)
    for key in CLIENT_QUERY_KEYS:
        value = (source.get(key) or "").strip()[:100]
        if value:
            kept[key] = value
    return kept.urlencode()


@staff_permission_required(CLIENT_VIEW)
@require_GET
def clients(request):
    from django.core.paginator import Paginator

    from apps.billing import pilot
    from apps.organizations import account_manager

    query = (request.GET.get("q") or "").strip()[:100]
    plan = request.GET.get("plan", "")
    plan = plan if plan in CLIENT_PLAN_FILTERS else ""
    show = request.GET.get("show", "")
    show = show if show in CLIENT_SHOW_FILTERS else ""

    organizations = Organization.objects.annotate(
        plan_rank=_current_plan_rank(),
        task_total=Count("tasks", distinct=True),
        open_total=Count("tasks", filter=Q(tasks__status__in=OPEN_STATUSES), distinct=True),
    )
    if query:
        matching = Organization.objects.filter(_client_search(query)).values("pk")
        organizations = organizations.filter(pk__in=matching)
    if plan:
        organizations = organizations.filter(plan_rank=0 if plan == "none" else int(plan))
    if show == "open":
        organizations = organizations.filter(open_total__gt=0)
    elif show == "pilot":
        organizations = organizations.filter(founders_pilot_at__isnull=False)
    elif show == "needs-manager":
        organizations = organizations.filter(plan_rank__gte=account_manager.DEDICATED_RANK).filter(
            Q(account_manager__isnull=True)
            | Q(account_manager__is_active=False)
            | ~Q(account_manager__staff_role__in=account_manager.MANAGER_ROLES)
        )
    organizations = organizations.select_related("subscription__plan", "account_manager").order_by(
        "name", "pk"
    )

    page = Paginator(organizations, CLIENTS_PER_PAGE).get_page(request.GET.get("page"))
    for organization in page.object_list:
        organization.current_plan = (
            organization.subscription.plan if organization.plan_rank else None
        )
        # The Dedicated plan promises a named account manager: flag any without one.
        organization.needs_manager = bool(
            organization.plan_rank >= account_manager.DEDICATED_RANK
            and account_manager.manager_for(organization) is None
        )
    # Super admins only: the people in each business, with their contact details.
    show_contacts = request.user.is_superuser
    if show_contacts:
        from apps.organizations.models import Membership

        people: dict = {}
        for membership in (
            Membership.objects.filter(organization__in=page.object_list)
            .select_related("user")
            .order_by("role", "user__full_name")
        ):
            people.setdefault(membership.organization_id, []).append(membership)
        for organization in page.object_list:
            organization.people = people.get(organization.pk, [])
    filtered = bool(query or plan or show)
    staff_access.log_list(request, "clients", count=len(page.object_list), searched=filtered)
    if show_contacts:
        from apps.audit import services as audit_service

        audit_service.record(
            action="staff.client_contacts_viewed",
            actor=request.user,
            resource_type="list",
            resource_id="clients",
            metadata={"businesses": len(page.object_list)},
        )
    base = _clients_query_string({"q": query, "plan": plan, "show": show})
    return render(
        request,
        "banda/staff/clients.html",
        {
            "page": page,
            "organizations": page.object_list,
            "query": query,
            "plan": plan,
            "show": show,
            "plans": CLIENT_PLAN_FILTERS.items(),
            "shows": CLIENT_SHOW_FILTERS.items(),
            "filtered": filtered,
            "page_query": base + "&" if base else "",
            "return_query": _clients_query_string(request.GET),
            "can_manage": has_perm(request.user, CLIENT_MANAGE),
            "managers": list(account_manager.eligible_managers())
            if has_perm(request.user, CLIENT_MANAGE)
            else [],
            "pilot": pilot.summary(),
            "show_contacts": show_contacts,
        },
    )


def _back_to_clients(request):
    """Back to the Clients page with the search and filters the form was sent from."""
    query = _clients_query_string(QueryDict(request.POST.get("return_query", "")))
    url = reverse("staff-clients")
    return redirect(f"{url}?{query}" if query else url)


@staff_permission_required(CLIENT_MANAGE)
@require_POST
def set_account_manager(request, organization_id):
    from apps.organizations import account_manager

    organization = Organization.objects.filter(pk=organization_id).first()
    if organization is None:
        raise Http404("Client not found")
    raw = (request.POST.get("manager") or "").strip()
    manager = None
    if raw:
        manager = (
            account_manager.eligible_managers().filter(pk=raw).first() if _is_uuid(raw) else None
        )
        if manager is None:
            messages.error(request, "Choose an active Operations, Support or Admin team member.")
            return _back_to_clients(request)
    try:
        account_manager.set_account_manager(
            actor=request.user, organization=organization, manager=manager
        )
    except DomainError as exc:
        messages.error(request, exc.message)
        return _back_to_clients(request)
    if manager:
        messages.success(
            request,
            f"{manager.full_name or manager.email} is now the account manager for {organization.name}.",
        )
    else:
        messages.success(request, f"{organization.name} no longer has an account manager.")
    return _back_to_clients(request)


def _is_uuid(value: str) -> bool:
    import uuid

    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True
