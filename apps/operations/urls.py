from django.urls import path

from . import views, views_audit, views_clients, views_queues

urlpatterns = [
    path("", views.dashboard, name="staff-dashboard"),
    path("pipeline/", views.pipeline, name="staff-pipeline"),
    path("queue/", views.queue, name="staff-queue"),
    path("needs-information/", views_queues.needs_information, name="staff-needs-information"),
    path("scoping/", views_queues.scoping_queue, name="staff-scoping"),
    path("assignments/", views_queues.workload, name="staff-workload"),
    path("deliverables/", views_queues.deliverables_queue, name="staff-deliverables"),
    path("my-cases/", views_queues.my_cases, name="staff-my-cases"),
    path("audit/", views_audit.audit_log, name="staff-audit"),
    path("clients/", views_clients.clients, name="staff-clients"),
    path("clients/<uuid:organization_id>/account-manager/", views_clients.set_account_manager,
         name="staff-client-account-manager"),
    path("tasks/<uuid:task_id>/", views.task_detail, name="staff-task-detail"),
    path("tasks/<uuid:task_id>/triage/", views.triage, name="staff-task-triage"),
    path("tasks/<uuid:task_id>/start-now/", views.fast_track_start, name="staff-task-fast-track"),
    path("tasks/<uuid:task_id>/move-to-scoping/", views.fast_track_undo, name="staff-task-move-to-scoping"),
    path(
        "tasks/<uuid:task_id>/request-information/",
        views.request_information,
        name="staff-task-request-info",
    ),
    path(
        "tasks/<uuid:task_id>/scoping/", views.begin_scoping, name="staff-task-scope"
    ),
    path("tasks/<uuid:task_id>/assign/", views.assign, name="staff-task-assign"),
    path("tasks/<uuid:task_id>/work-country/", views.confirm_work_country, name="staff-task-work-country"),
    path("flags/<uuid:flag_id>/resolve/", views.resolve_account_flag, name="staff-flag-resolve"),
    path(
        "tasks/<uuid:task_id>/assignment/accept/",
        views.accept_assignment,
        name="staff-assignment-accept",
    ),
    path(
        "tasks/<uuid:task_id>/work-log/",
        views.add_work_log,
        name="staff-task-worklog",
    ),
    path(
        "tasks/<uuid:task_id>/deliverable/",
        views.submit_deliverable,
        name="staff-deliverable-submit",
    ),
    path(
        "tasks/<uuid:task_id>/resume-work/",
        views.resume_work,
        name="staff-resume-work",
    ),
    path(
        "tasks/<uuid:task_id>/start-revision/",
        views.start_revision,
        name="staff-start-revision",
    ),
    path("tasks/<uuid:task_id>/hold/", views.hold, name="staff-task-hold"),
    path("tasks/<uuid:task_id>/resume/", views.resume, name="staff-task-resume"),
    path("tasks/<uuid:task_id>/cancel/", views.cancel, name="staff-task-cancel"),
]
