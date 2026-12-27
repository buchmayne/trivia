from quiz.ai_draft_admin import admin_urls
from django.urls import path, include
from . import views
from quiz.views import landing_page_view

urlpatterns = [
    path("admin/", admin_urls()),
    path("accounts/", include("allauth.urls")),
    path("health/", views.health_check, name="health_check"),
    path("quiz/", include("quiz.urls")),
    path("", landing_page_view, name="home"),
]
