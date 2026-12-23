from django.urls import path

from . import demo_simulator_views, views

app_name = "recovery"

urlpatterns = [
    # Exact paths, no trailing slash (no redirect for machine callers).
    path("api/v1/kipps/get_deal_context", views.get_deal_context, name="get_deal_context"),
    path("api/v1/kipps/escalate_deal", views.escalate_deal, name="escalate_deal"),
    path("api/v1/kipps/close_recovery", views.close_recovery, name="close_recovery"),
    path("api/v1/kipps/find_alternatives", views.find_alternatives, name="find_alternatives"),
    path("api/v1/kipps/create_revised_quote", views.create_revised_quote, name="create_revised_quote"),
    path("api/v1/kipps/present_original_offer", views.present_original_offer, name="present_original_offer"),
    path("api/v1/kipps/confirm_order", views.confirm_order, name="confirm_order"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("dashboard/pipeline/", views.pipeline, name="pipeline"),
    path("dashboard/inbox/", views.inbox, name="inbox"),
    path("dashboard/deals/<str:reference>/", views.deal_detail, name="deal_detail"),
    path("dashboard/catalogue/", views.catalogue, name="catalogue"),
    path("dashboard/demo-simulator/<str:reference>/", demo_simulator_views.demo_simulator, name="demo_simulator"),
]
