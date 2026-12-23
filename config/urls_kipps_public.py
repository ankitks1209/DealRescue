"""Public-only URLconf for Kipps HTTPS tunnel exposure (Stage 7.2).

Mounts ONLY the seven approved Bearer-authenticated Kipps JSON POST functions.
Django Admin (/admin/), staff dashboard (/dashboard/), and auth routes
(/accounts/) are deliberately absent and return 404.
"""
from django.urls import path

from recovery import views

urlpatterns = [
    path("api/v1/kipps/get_deal_context", views.get_deal_context, name="get_deal_context"),
    path("api/v1/kipps/escalate_deal", views.escalate_deal, name="escalate_deal"),
    path("api/v1/kipps/close_recovery", views.close_recovery, name="close_recovery"),
    path("api/v1/kipps/find_alternatives", views.find_alternatives, name="find_alternatives"),
    path("api/v1/kipps/create_revised_quote", views.create_revised_quote, name="create_revised_quote"),
    path("api/v1/kipps/present_original_offer", views.present_original_offer, name="present_original_offer"),
    path("api/v1/kipps/confirm_order", views.confirm_order, name="confirm_order"),
]
